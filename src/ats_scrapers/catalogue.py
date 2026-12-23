"""A scraper for a row of the companies catalogue: a row of
:func:`~ats_scrapers.find_company` or ``Client().companies()``, or of an
``ats-companies/{ats}.csv`` file.

A row's ``slug`` identifies its board, but not every scraper takes it.
Oracle, Workday, SuccessFactors and a few others read the board's address
(``url``), which carries a host the slug does not give.
:func:`scraper_for` passes each scraper what it takes.
"""

from __future__ import annotations

import inspect
import json
import math
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlparse

if TYPE_CHECKING:
    from ats_scrapers.scrapers.base import BaseScraper

# Read from the board's address: the slug gives no host.
_FROM_URL = frozenset(
    {"adp", "jibe", "keka", "phenom", "successfactors", "talentbrew", "talentio", "workday"}
)
# Slugs these scrapers take in lower case; without one, the slug in the address.
_LOWER = {
    "ashby": re.compile(r"https?://jobs\.ashbyhq\.com/([^/?#]+)", re.IGNORECASE),
    "greenhouse": re.compile(
        r"https?://(?:job-boards|boards)\.greenhouse\.io/([^/?#]+)", re.IGNORECASE
    ),
    "personio": re.compile(r"https?://([a-z0-9][a-z0-9-]+)\.jobs\.personio\.com", re.IGNORECASE),
    "rippling": re.compile(r"https?://ats\.rippling\.com/([a-z0-9][a-z0-9-]+)", re.IGNORECASE),
}
_LEVER_BOARD = re.compile(r"https?://jobs\.(?P<eu>eu\.)?lever\.co/(?P<slug>[^/?#]+)", re.IGNORECASE)
_AVATURE_HOST = re.compile(r"https?://([a-z0-9][a-z0-9-]+)\.avature\.net", re.IGNORECASE)
_RECRUITEE_HOST = re.compile(r"https?://([a-z0-9][a-z0-9-]+)\.recruitee\.com", re.IGNORECASE)
_ICIMS_CAREERS = re.compile(r"careers-([a-z0-9-]+)\.icims\.com")

# Sources whose jobs take the row's name: their boards name no employer, or
# name it by its slug.
_NAMED = frozenset(
    {
        "adp",
        "applicantpro",
        "applitrack",
        "avature",
        "beisen",
        "beisen_legacy",
        "bite",
        "bizneo",
        "brassring",
        "career_site",
        "catsone",
        "clearcompany",
        "comeet",
        "compleo",
        "concludis",
        "cornerstone",
        "coveto",
        "crelate",
        "darwinbox",
        "dayforce",
        "dvinci",
        "easycruit",
        "eightfold",
        "emply",
        "eploy",
        "factorial",
        "feishu_hire",
        "greenhouse",
        "greeting",
        "hireology",
        "hiretrue",
        "homerun",
        "isolved_hire",
        "jibe",
        "jobscore",
        "jobtoolz",
        "jobvite",
        "kallidus",
        "keka",
        "manatal",
        "neogov",
        "ninehire",
        "onapply",
        "oracle",
        "pageup",
        "paradox",
        "paradox_olivia",
        "paycom",
        "paycor",
        "paylocity",
        "peopleadmin",
        "quickin",
        "reachmee",
        "recruiterflow",
        "softgarden",
        "solides",
        "successfactors",
        "talentbrew",
        "talentio",
        "talentsoft",
        "taleo_enterprise",
        "traffit",
        "ukg",
        "varbi",
        "wantedly",
        "wintalent",
        "workday",
        "zoho_recruit",
    }
)


def scraper_for(company: Any, *, ats: str | None = None, **kwargs: Any) -> BaseScraper:
    """The scraper for a catalogue row: a mapping, a pandas row or a named
    tuple with ``ats`` (or pass ``ats=``), ``slug``, ``url`` and ``name``.

    >>> from ats_scrapers import find_company, scraper_for
    >>> jobs = scraper_for(find_company("openai").iloc[0]).fetch()

    ``kwargs`` go to the scraper and win over what the row gives.
    """
    row = _row(company)
    source = (ats or row.get("ats") or "").strip().lower()
    if not source:
        raise ValueError("the row names no ats: pass ats=")
    target = scraper_input(source, row)
    if not target:
        raise ValueError(f"the {source} row has no slug or url")
    # Importing the scrapers package registers every scraper.
    from ats_scrapers.scrapers.base import ScraperRegistry

    cls = ScraperRegistry.get(source)
    accepted = inspect.signature(cls).parameters
    options = {k: v for k, v in _options(source, row).items() if k in accepted}
    return cls(target, **{**options, **kwargs})


def scraper_input(ats: str, company: Any) -> str | None:
    """What :func:`scraper_for` passes the scraper of ``ats`` as its board."""
    row = _row(company)
    slug, url, name = row.get("slug", ""), row.get("url", ""), row.get("name", "")
    if ats == "oracle":
        return _oracle(url) or slug or None
    if ats == "taleo":
        if url:
            return url if url.startswith("http") else f"https://{url}"
        return slug or None
    if ats == "icims":
        return _icims(url) or slug or name or None
    if ats == "avature":
        return _avature(slug, url) or name or None
    if ats == "recruitee":
        if slug:
            hosted = url.startswith("http") and ".recruitee.com" not in urlparse(url).netloc
            return url.rstrip("/") if hosted else slug.lower()
        found = _RECRUITEE_HOST.match(url)
        return found.group(1).lower() if found else name or None
    if ats == "lever":
        board = _lever_board(row)
        return unquote(board.group("slug")) if board else slug or name or None
    if ats in _LOWER:
        if slug:
            return slug.lower()
        found = _LOWER[ats].match(url)
        return found.group(1).lower() if found else name or None
    if ats == "eightfold":
        raw = (slug or url or name).replace("https://", "").replace("http://", "")
        return raw.split("/")[0].split(".")[0] or None
    if ats in {"gem", "herp", "join_com"}:
        last = url.rstrip("/").rsplit("/", 1)[-1]
        value = slug or last or name
        return (value.lower() if ats != "gem" else value) or None
    if ats == "mercor":
        return "mercor"
    if ats == "successfactors":
        return url.rstrip("/") or slug or name or None
    if ats in _FROM_URL:
        return url or slug or name or None
    return slug or url or name or None


def _options(ats: str, row: dict[str, str]) -> dict[str, Any]:
    name, url = row.get("name", ""), row.get("url", "")
    options: dict[str, Any] = {}
    if ats in _NAMED and name and not (ats == "greenhouse" and _slug_as_name(name, row)):
        options["company_name"] = name
    if ats == "icims":
        # Only the file's own column: iCIMS boards name their employer.
        options["company_name"] = row.get("company_name") or None
    if ats == "lever" and (board := _lever_board(row)) and board.group("eu"):
        options["region"] = "eu"
    if ats == "phenom":
        options["locale"] = row.get("locale") or "en_us"
        options["country"] = row.get("country") or "us"
    if ats == "eightfold":
        if url.startswith("http"):
            parsed = urlparse(url)
            options["base_url"] = (
                f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else url.rstrip("/")
            )
        if row.get("domain"):
            options["domain"] = row["domain"]
    if ats == "career_site" and url:
        options["sitemap"] = url
    if ats == "feishu_hire" and row.get("sites"):
        options["sites"] = row["sites"]
    if ats == "applitrack" and row.get("country_iso"):
        options["country_iso"] = row["country_iso"]
    return options


def _row(company: Any) -> dict[str, str]:
    """``company`` as text columns; a missing value (None, NaN) is empty."""
    if isinstance(company, Mapping):
        found = dict(company)
    elif hasattr(company, "to_dict"):
        found = company.to_dict()
    elif hasattr(company, "_asdict"):
        found = company._asdict()
    else:
        raise TypeError(
            f"a catalogue row is a mapping or a pandas row, not {type(company).__name__}"
        )
    row = {
        str(k): ("" if v is None or (isinstance(v, float) and math.isnan(v)) else str(v).strip())
        for k, v in found.items()
    }
    # The hosted directory keeps a file's other columns in one JSON column.
    options = json.loads(row.pop("options", "") or "{}")
    return {
        **{str(k): str(v).strip() for k, v in options.items()},
        **{k: v for k, v in row.items() if v},
    }


def _oracle(url: str) -> str | None:
    """The pod's origin and the site the address names."""
    if not url.startswith(("http://", "https://")):
        return url or None
    parsed = urlparse(url)
    if not parsed.netloc:
        return url
    site = (parse_qs(parsed.query).get("site_number") or [""])[0]
    if not site and (found := re.search(r"/sites/([^/?#]+)", parsed.path)):
        site = found.group(1)
    base = f"{parsed.scheme}://{parsed.netloc}"
    return f"{base}?site_number={site}" if site else base


def _icims(url: str) -> str | None:
    """A ``careers-`` host gives its slug; any other iCIMS host only its origin,
    to which the scraper adds the listing path."""
    parsed = urlparse(url) if url else None
    host = (parsed.hostname or "").lower() if parsed else ""
    if found := _ICIMS_CAREERS.fullmatch(host):
        return found.group(1)
    if parsed and host.endswith(".icims.com"):
        return f"{parsed.scheme or 'https'}://{parsed.netloc}"
    return None


def _avature(slug: str, url: str) -> str | None:
    if slug:
        if slug.startswith(("http://", "https://")):
            return slug
        if url.startswith("http") and (base := _avature_base(url)):
            return base
        return slug.lower()
    if url.startswith("http"):
        found = _AVATURE_HOST.match(url)
        return found.group(1).lower() if found else _avature_base(url)
    return None


def _avature_base(url: str) -> str | None:
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return None
    path = parsed.path.rstrip("/")
    if path == "/careers/SearchJobs":
        return None
    return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/")


def _lever_board(row: dict[str, str]) -> re.Match[str] | None:
    for column in ("url", "slug"):
        if found := _LEVER_BOARD.match(row.get(column, "")):
            return found
    return None


def _slug_as_name(name: str, row: dict[str, str]) -> bool:
    """A name that is the slug in lower case (``laporteusa``) names no one."""
    slug = scraper_input("greenhouse", row) or ""

    def norm(value: str) -> str:
        return re.sub(r"[^a-z0-9]", "", value.casefold())

    return name == name.lower() and norm(name) == norm(slug)


__all__ = ["scraper_for", "scraper_input"]
