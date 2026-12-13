"""Bending Spoons careers scraper.

Bending Spoons publishes its open positions on its own site,
``https://jobs.bendingspoons.com``. The site is rendered on the server by
Next.js: its front page embeds every position in ``__NEXT_DATA__``
(``props.pageProps.list``), each with the same object its page
``/positions/{id}`` embeds, so one request reads everything.

A position names its offices ("Milan (Italy)", "Atlanta (GA)", each with its
country) and whether it can be done fully remote, from the countries the site
lists as eligible or from countries named on the position. The site states no
posting date.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any, ClassVar

from pydantic import HttpUrl

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job, JobLocation, WorkplaceType
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._job_places import country_from_name, distinct_places, job_location
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

JOBS_URL = "https://jobs.bendingspoons.com/"
POSITION_URL = "https://jobs.bendingspoons.com/positions/{id}"
COMPANY = "Bending Spoons"
MAX_DESCRIPTION_CHARS = 25_000

_NEXT_DATA = re.compile(
    r"<script\b(?=[^>]*\bid\s*=\s*['\"]__NEXT_DATA__['\"])[^>]*>(.*?)</script>", re.DOTALL
)
_POSITION_ID = re.compile(r"[0-9A-Za-z_-]+")
# "Milan (Italy)", "London (UK)", "Atlanta (GA)".
_OFFICE = re.compile(r"(?P<city>[^()]+?)\s*\((?P<area>[^()]+)\)")
# Section headings as the position page prints them.
_SECTIONS = (
    ("responsibilities", "A few examples of your responsibilities"),
    ("requirements", "What we look for"),
    ("sellingPoints", "What we offer"),
)
_AMOUNT = r"\d{1,3}(?:,\d{3})+|\d+"
# "€100,800", "$257,642", "270,000 zł".
_MONEY = re.compile(rf"(?P<pre>[€£$])\s*(?P<before>{_AMOUNT})|(?P<after>{_AMOUNT})\s*(?P<post>zł)")
_CURRENCIES = {"€": "EUR", "£": "GBP", "$": "USD", "zł": "PLN"}
# A sentence about the salary, not about relocation, bonuses, equity or other extras.
_PAY_WORDS = re.compile(r"\b(?:salar(?:y|ies)|compensation|pay|offers?|wages?)\b", re.IGNORECASE)
_EXTRAS = re.compile(
    r"\b(?:relocat\w*|bonus\w*|equity|stipends?|allowances?|signing|sign-on|reimburs\w*"
    r"|referrals?|budgets?|insurance)\b",
    re.IGNORECASE,
)
_RANGE_JOIN = re.compile(r"\s*(?:to|-|–)\s*", re.IGNORECASE)
_UP_TO = re.compile(r"\bup to\s*$", re.IGNORECASE)
_FLOOR = re.compile(r"\b(?:starting (?:at|from)|from|at least)\s*$", re.IGNORECASE)
# "up to £316,052 in London or €240,330 elsewhere": the second amount is a ceiling too.
_ALTERNATIVE = re.compile(r"\bor\s*$", re.IGNORECASE)
_SCHEDULES: dict[str, EmploymentType] = {"full_time": "FULL_TIME", "part_time": "PART_TIME"}


@ScraperRegistry.register(ATSType.BENDING_SPOONS)
class BendingSpoonsScraper(BaseScraper):
    """Bending Spoons scraper: ``company_slug`` is informational; there is one board."""

    ats = ATSType.BENDING_SPOONS

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml",
    }

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher() as fetch:
            page = await fetch.get_text(JOBS_URL)
        rows = _positions(page)
        jobs: dict[str, Job] = {}
        for row in rows:
            job = self._parse_position(row)
            if job is not None:
                jobs.setdefault(job.ats_id or "", job)
        if rows and not jobs:
            raise ScraperError("Bending Spoons careers listed no active position")
        return list(jobs.values())

    def _parse_position(self, row: object) -> Job | None:
        if not isinstance(row, dict):
            raise ScraperError("Bending Spoons careers listed a position that is not an object")
        if row.get("isEvent") is True or row.get("status", "active") != "active":
            return None
        position_id, title = _text(row.get("id")), _text(row.get("jobTitle"))
        if not position_id or not _POSITION_ID.fullmatch(position_id) or not title:
            raise ScraperError(
                f"Bending Spoons careers listed a position without an id or title: {position_id!r}"
            )

        offices = [_office(office) for office in _dicts(row.get("officeLocations"))]
        remote_countries = _dicts(row.get("additionalRemoteWorkCountries"))
        places = distinct_places([*offices, *map(_remote_place, remote_countries)])
        remote = row.get("availableAsRemoteInDefaultCountries") is True or bool(remote_countries)
        workplace: WorkplaceType | None = None
        if remote:
            workplace = "onsite_or_remote" if any(offices) else "remote"
        location = "; ".join(place.label for place in places or ())
        if not location and remote:
            location = "Fully remote from eligible countries"

        contracts = [value for value in row.get("typesOfContract") or [] if isinstance(value, str)]
        schedule = _text(row.get("workSchedule"))
        teams = [team for team in map(_text, row.get("typesOfWork") or []) if team]
        salary = _salary(row.get("sellingPoints"))
        raw = {
            "types_of_contract": contracts or None,
            "work_schedule": schedule,
            "suitable_for_students_and_new_graduates": row.get("suitableForStudentsAndNewGraduates"),
        }

        return Job(
            url=HttpUrl(POSITION_URL.format(id=position_id)),
            title=title,
            company=COMPANY,
            ats_type=ATSType.BENDING_SPOONS,
            ats_id=position_id,
            location=location or None,
            locations=places,
            country_iso=places[0].country_iso if places else None,
            is_remote=True if remote else None,
            workplace_type=workplace,
            employment_type=_employment_type(contracts, schedule),
            engagement_type=engagement_from_label(contracts[0]) if len(contracts) == 1 else None,
            commitment=_contract_text(contracts),
            department=", ".join(dict.fromkeys(teams)) or None,
            description=_description(row) if self.include_descriptions else None,
            fetched_at=datetime.now(UTC),
            raw={key: value for key, value in raw.items() if value is not None} or None,
            **salary,
        )


def _positions(page: str) -> list[Any]:
    match = _NEXT_DATA.search(page)
    try:
        data = json.loads(match.group(1)) if match else None
    except ValueError:
        data = None
    props = data.get("props") if isinstance(data, dict) else None
    page_props = props.get("pageProps") if isinstance(props, dict) else None
    rows = page_props.get("list") if isinstance(page_props, dict) else None
    if not isinstance(rows, list):
        raise ScraperError("Bending Spoons careers page carries no position list")
    return rows


def _office(office: dict[str, Any]) -> JobLocation | None:
    country = office.get("country")
    if not isinstance(country, dict):
        country = {}
    iso, name = _text(country.get("isoCode")), _text(country.get("name"))
    title = _text(office.get("title"))
    match = _OFFICE.fullmatch(title or "")
    city = match["city"] if match else None
    area = match["area"] if match else None
    named = country_from_name(area) if area else None
    # The brackets hold the country ("Italy", "UK") or a US state ("GA").
    region = area if area and (named is None or (iso is not None and named != iso)) else None
    return job_location(title, city=city, region=region, country=name, country_code=iso)


def _remote_place(country: dict[str, Any]) -> JobLocation | None:
    iso, name = _text(country.get("isoCode")), _text(country.get("name"))
    if not (name or iso):
        return None
    return job_location(f"Remote - {name or iso}", country=name, country_code=iso)


def _employment_type(contracts: list[str], schedule: str | None) -> EmploymentType | None:
    if contracts and all(contract == "internship" for contract in contracts):
        return "INTERN"
    # "full_time_and_part_time" offers both: no one type.
    return _SCHEDULES.get(schedule or "")


def _contract_text(contracts: list[str]) -> str | None:
    """The contract as the position page prints it: "Permanent or fixed-term"."""
    words = [contract.replace("_", "-") for contract in contracts]
    if not words:
        return None
    text = words[0] if len(words) == 1 else f"{', '.join(words[:-1])} or {words[-1]}"
    return text[:1].upper() + text[1:]


def _description(row: dict[str, Any]) -> str | None:
    parts = [_html_text(row.get("highLevelDescription"))]
    for key, heading in _SECTIONS:
        entries = [text for text in map(_entry_text, row.get(key) or []) if text]
        if entries:
            parts += [heading, *entries]
    process = row.get("selectionProcess")
    if isinstance(process, dict) and (text := _html_text(process.get("description"))):
        parts += ["The selection process", text]
    return "\n".join(part for part in parts if part)[:MAX_DESCRIPTION_CHARS] or None


def _entry_text(entry: object) -> str:
    """A responsibility (rich text), or a requirement or perk (a title and its text)."""
    if not isinstance(entry, dict):
        return _html_text(entry)
    title, body = _text(entry.get("title")) or "", _html_text(entry.get("description"))
    if title and body:
        return f"{title}{'' if title[-1] in '.!?:' else '.'} {body}"
    return title or body


def _salary(points: object) -> dict[str, Any]:
    """The pay of the perk marked as pay, else of the perk that states pay: its
    pay sentences as written, and their floor and ceiling when every amount is
    in one currency. "up to X" is only a ceiling, "starting at X" only a floor."""
    perks = _dicts(points)
    marked = [perk for perk in perks if perk.get("isPay") is True]
    sentences: list[str] = []
    for perk in marked or perks:
        text = " ".join(_html_text(perk.get("description")).split())
        sentences = [part for part in re.split(r"(?<=[.!?])\s+", text) if _is_pay(part)]
        if sentences:
            break
    if not sentences:
        return {}
    summary = " ".join(sentences)
    fields: dict[str, Any] = {"salary_summary": summary}
    if re.search(r"\bannual(?:ly)?\b|\bper year\b", summary, re.IGNORECASE):
        fields["salary_period"] = "YEAR"
    bounds = [bound for sentence in sentences for bound in _bounds(sentence)]
    if len({symbol for _, _, symbol in bounds}) == 1:
        floors = [value for kind, value, _ in bounds if kind != "max"]
        ceilings = [value for kind, value, _ in bounds if kind != "min"]
        fields.update(
            salary_min=min(floors, default=None),
            salary_max=max(ceilings, default=None),
            salary_currency=_CURRENCIES[bounds[0][2]],
        )
    return fields


def _is_pay(sentence: str) -> bool:
    return bool(
        _MONEY.search(sentence) and _PAY_WORDS.search(sentence) and not _EXTRAS.search(sentence)
    )


def _bounds(sentence: str) -> list[tuple[str, float, str]]:
    """Each amount of a pay sentence as ("min" | "max" | "both", value, symbol)."""
    matches = list(_MONEY.finditer(sentence))
    bounds: list[tuple[str, float, str]] = []
    index = 0
    while index < len(matches):
        match = matches[index]
        value, symbol = float((match["before"] or match["after"]).replace(",", "")), (
            match["pre"] or match["post"]
        )
        following = matches[index + 1] if index + 1 < len(matches) else None
        if following and _RANGE_JOIN.fullmatch(sentence[match.end() : following.start()]):
            high = float((following["before"] or following["after"]).replace(",", ""))
            bounds += [("min", value, symbol), ("max", high, following["pre"] or following["post"])]
            index += 2
            continue
        before = sentence[matches[index - 1].end() if index else 0 : match.start()]
        if index and bounds and _ALTERNATIVE.search(before):
            kind = bounds[-1][0]
        elif _UP_TO.search(before):
            kind = "max"
        elif _FLOOR.search(before):
            kind = "min"
        else:
            kind = "both"
        bounds.append((kind, value, symbol))
        index += 1
    return bounds


def _dicts(value: object) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _html_text(value: object) -> str:
    """Rich text of the site: HTML whose plain line breaks are paragraph breaks."""
    if not isinstance(value, str) or not value.strip():
        return ""
    return parse_html(value.replace("\n", "<br>")).lines()


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split()) or None
