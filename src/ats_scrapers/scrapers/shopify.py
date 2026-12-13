"""Shopify careers scraper.

Shopify publishes its open roles on its own careers site. ``/careers`` (where
``/careers/search`` redirects) embeds every role in the props of its role
browser, inside the page's ``rmx-data`` script: id, title, places, discipline
and the path of the role's page. The text, the posting date and the employment
type come from each role's page, ``/careers/{slug}_{id}``, as schema.org
microdata.

robots.txt disallows the search page with a query and the ``.data`` routes;
neither is read. The pages are cached for up to a day, so a role on the list
may already be closed: its page then answers 410 and the role is left out.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urljoin

from pydantic import HttpUrl

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job, JobLocation
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._job_places import distinct_places, job_location, label_country
from ats_scrapers.scrapers._posting_detail import fill_missing
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.scrapers._htmltree import Node

CAREERS_URL = "https://www.shopify.com/careers"
COMPANY = "Shopify"
DETAIL_CONCURRENCY = 4
MAX_DESCRIPTION_CHARS = 25_000

_GONE = frozenset({404, 410})
_RMX_DATA = re.compile(
    r"<script\b(?=[^>]*\bid\s*=\s*['\"]rmx-data['\"])[^>]*>(.*?)</script>", re.DOTALL
)
# "Remote - Ireland": a remote scope, here a country.
_REMOTE = re.compile(r"^remote\b[\s:,\-–]*", re.IGNORECASE)
_EMPLOYMENT: dict[str, EmploymentType] = {
    "FULLTIME": "FULL_TIME",
    "PARTTIME": "PART_TIME",
    "CONTRACT": "CONTRACT",
    "CONTRACTOR": "CONTRACT",
    "INTERN": "INTERN",
    "INTERNSHIP": "INTERN",
    "TEMPORARY": "TEMPORARY",
}


@ScraperRegistry.register(ATSType.SHOPIFY)
class ShopifyScraper(BaseScraper):
    """Shopify scraper: ``company_slug`` is informational; there is one board."""

    ats = ATSType.SHOPIFY
    # Cloudflare fronts the site.
    fetch_escalate = True

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml",
    }

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher() as fetch:
            page = await fetch.get_text(CAREERS_URL)
            jobs: dict[str, Job] = {}
            for role in _roles(page):
                job = _parse_role(role)
                jobs.setdefault(job.ats_id or "", job)
            listed = list(jobs.values())
            if not self.include_descriptions:
                return listed
            gone: set[str] = set()

            async def read(job: Job) -> None:
                if not await _read_posting(fetch, job):
                    gone.add(job.ats_id or "")

            await fill_missing(listed, read, DETAIL_CONCURRENCY)
        return [job for job in listed if job.ats_id not in gone]

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description

        async def run() -> str | None:
            async with self.make_fetcher() as fetch:
                await _read_posting(fetch, job)
            return job.description

        return self._run_sync(run())


def _roles(page: str) -> list[Any]:
    match = _RMX_DATA.search(page)
    try:
        data = json.loads(match.group(1)) if match else None
    except ValueError:
        data = None
    islands = data.get("h") if isinstance(data, dict) else None
    for island in islands.values() if isinstance(islands, dict) else ():
        props = island.get("props") if isinstance(island, dict) else None
        roles = props.get("roles") if isinstance(props, dict) else None
        if isinstance(roles, list):
            return roles
    raise ScraperError("Shopify careers page carries no role list")


def _parse_role(role: object) -> Job:
    if not isinstance(role, dict):
        raise ScraperError("Shopify careers listed a role that is not an object")
    role_id, title, path = _text(role.get("id")), _text(role.get("title")), _text(role.get("href"))
    if not role_id or not title or not path or not path.startswith("/careers/"):
        raise ScraperError(f"Shopify careers listed a role without an id, title or page: {role_id!r}")

    values = role.get("locations")
    labels = list(dict.fromkeys(
        label for label in map(_text, values if isinstance(values, list) else []) if label
    ))
    places = distinct_places(_place(label) for label in labels)
    remote = [bool(_REMOTE.match(label)) for label in labels]
    discipline = _text(role.get("discipline"))
    quests = [quest for quest in role.get("quests") or [] if isinstance(quest, str) and quest]

    return Job(
        url=HttpUrl(urljoin(CAREERS_URL, path)),
        title=title,
        company=COMPANY,
        ats_type=ATSType.SHOPIFY,
        ats_id=role_id,
        # The listing's own text joins the same places with commas and one
        # "Remote - " prefix: the labels name each place in full.
        location="; ".join(labels) or _text(role.get("location")),
        locations=places,
        country_iso=places[0].country_iso if places else None,
        is_remote=True if any(remote) else None,
        workplace_type="remote" if remote and all(remote) else None,
        # "<General>" stands for no discipline.
        department=discipline if discipline and not discipline.startswith("<") else None,
        fetched_at=datetime.now(UTC),
        raw={"quests": quests} if quests else None,
    )


def _place(label: str) -> JobLocation | None:
    """One place of the list: "London", "China", "Remote - Ireland" or
    "Remote - Americas". A bare "Remote" is a work mode, not a place."""
    return job_location(label, country_code=label_country(_REMOTE.sub("", label, count=1)))


async def _read_posting(fetch: Fetcher, job: Job) -> bool:
    """Fill ``job`` from its page. False when the page says the role is gone."""
    response = await fetch.request("GET", str(job.url), handled=_GONE)
    if response.status_code in _GONE:
        return False
    posting = next(
        (
            node for node in parse_html(response.text).walk()
            if node.attrs.get("itemtype") == "https://schema.org/JobPosting"
        ),
        None,
    )
    # A page about another role (a redirect) says nothing about this one.
    if posting is None or posting.attrs.get("data-component-extra-job-posting-id") != job.ats_id:
        return True
    fields: dict[str, Node] = {}
    for node in posting.walk():
        fields.setdefault(node.attrs.get("itemprop", ""), node)
    if (body := fields.get("description")) is not None:
        job.description = body.lines()[:MAX_DESCRIPTION_CHARS] or None
    if (posted := _content(fields, "datePosted")) is not None:
        job.posted_at = _date(posted) or job.posted_at
    if (kind := _content(fields, "employmentType")) is not None:
        job.employment_type = _EMPLOYMENT.get(re.sub(r"[\s_-]", "", kind).upper())
        job.engagement_type = engagement_from_label(kind)
    return True


def _content(fields: dict[str, Node], name: str) -> str | None:
    node = fields.get(name)
    return _text(node.attrs.get("content")) if node is not None else None


def _date(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split()) or None
