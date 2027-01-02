"""The employer's own website, as its board links it.

A board's logo link, website link or website field names the employer's
site. A value is kept only when it can be one: an http(s) URL on a named,
public host that is not an ATS, a job board, a social profile or a link
shortener. A value without a scheme gets ``https://``.
"""

from __future__ import annotations

import ipaddress
import json
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from pydantic import HttpUrl, TypeAdapter, ValidationError

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from ats_scrapers.models import Job

# Domains whose pages are never an employer's own site. A host on one of them,
# or under it, is dropped.
NOT_WEBSITES = frozenset({
    # ATSs and their hosted career sites.
    "adp.com", "applicantpro.com", "applitrack.com", "applytojob.com", "ashbyhq.com", "avature.net",
    "bamboohr.com", "betterteam.com", "brassring.com", "breezy.hr", "careerplug.com", "careers-page.com", "catsone.com", "clearcompany.com",
    "comeet.co", "comeet.com", "compleo.com.br", "concludis.de", "crelate.com", "csod.com", "dayforcehcm.com", "dvinci-hr.com", "dvinci.de", "easycruit.com", "eightfold.ai", "emply.com", "eploy.net", "factorial.co", "factorial.com", "factorial.es", "factorial.fr", "factorial.it", "factorial.mx", "factorialhr.com", "factorialhr.com.br", "factorialhr.de", "factorialhr.es", "factorialhr.fr", "factorialhr.it", "factorialhr.pt", "governmentjobs.com", "greenhouse.io", "gusto.com", "harri.com", "higherme.com", "hireology.com",
    "hiretrue-prod.com", "hiretrue.co", "hiringthing.com", "homerun.co",
    "icims.com", "isolvedhire.com", "jazzhr.com", "jobscore.com", "jobvite.com", "join.com", "kallidusrecruit.com", "lever.co", "manatal.com",
    "myworkdayjobs.com", "myworkdaysite.com", "neogov.com", "newtonsoftware.com", "oraclecloud.com", "pageuppeople.com", "paycomonline.net",
    "paradox.ai", "paycor.com", "paylocity.com", "peopleadmin.com", "personio.com", "personio.de", "phenompeople.com", "pinpointhq.com", "quickin.io",
    "recruitee.com", "recruitingbypaycor.com", "recruiterflow.com", "refline.ch", "rippling.com", "sapsf.com", "sapsf.eu", "smartrecruiters.com", "softgarden.de",
    "softgarden.io", "solides.com.br", "solides.jobs", "successfactors.com", "successfactors.eu", "taleo.net", "teamtailor.com", "traffit.com",
    "ukg.net", "ultipro.com", "workable.com", "workday.com", "zohorecruit.com", "zohorecruit.eu",
    # Job boards. A SmartRecruiters hotel board links its recruiter page on caterer.com.
    "careerstructure.com", "cwjobs.co.uk", "jobsite.co.uk", "retailchoice.com",
    "caterer.com", "cv-library.co.uk", "glassdoor.com", "indeed.com", "jobs.ac.uk", "monster.com", "reed.co.uk",
    "stepstone.de", "totaljobs.com", "welcometothejungle.com", "ziprecruiter.com",
    # Social profiles and link shorteners.
    "bit.ly", "facebook.com", "github.com", "instagram.com", "linkedin.com", "linktr.ee", "lnkd.in",
    "t.co", "tiktok.com", "tinyurl.com", "twitter.com", "x.com", "xing.com", "youtube.com",
})

_URL = TypeAdapter(HttpUrl)
_LD_JSON_RE = re.compile(
    r"<script[^>]+type\s*=\s*[\"']?application/ld\+json[\"']?[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL
)
# Names that never reach a public site.
_INTERNAL = ("home", "internal", "intranet", "lan", "local", "localhost", "corp", "example", "invalid", "test")


def company_website(value: object) -> HttpUrl | None:
    """``value`` as the employer's website, or ``None`` when it cannot be one."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or any(c.isspace() for c in text):
        return None
    if text.startswith("//"):
        text = "https:" + text
    elif "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    # A user name in the address is a mailto: or a trick, never a site.
    if parts.scheme not in ("http", "https") or "@" in parts.netloc:
        return None
    # A numeric last label is an address, however written (``127.1``).
    if "." not in host or _is_address(host) or host.rsplit(".", 1)[-1].isdigit():
        return None
    if host.rsplit(".", 1)[-1] in _INTERNAL:
        return None
    if any(host == domain or host.endswith("." + domain) for domain in NOT_WEBSITES):
        return None
    try:
        return _URL.validate_python(urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, "")))
    except ValidationError:
        return None


def with_company_website(jobs: Iterable[Job], value: object) -> None:
    """Give every job of one board the website ``value`` names, when it names one."""
    website = company_website(value)
    if website is not None:
        for job in jobs:
            job.company_website = website


def organization_link(organization: object, key: str = "url") -> str | None:
    """The first ``key`` (``url`` or ``sameAs``, one value or a list) of a
    JSON-LD organization that can be the employer's site."""
    found = organization.get(key) if isinstance(organization, dict) else None
    for value in found if isinstance(found, list) else [found]:
        if isinstance(value, str) and company_website(value) is not None:
            return value.strip()
    return None


def jsonld_organization_url(html: str, *, key: str = "url", posting_id: str | None = None) -> str | None:
    """The first ``key`` of an organization in the page's JSON-LD that can be
    the employer's site: an ``Organization`` itself, or a posting's
    ``hiringOrganization``. With ``posting_id``, only consider the hiring
    organization of the posting with that identifier."""
    for block in _LD_JSON_RE.findall(html):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for item in _walk(data):
            types = item.get("@type")
            if not isinstance(types, list):
                types = [types]
            org = item.get("hiringOrganization")
            if posting_id is not None:
                identifier = item.get("identifier")
                if (
                    "JobPosting" not in types
                    or not isinstance(identifier, dict)
                    or identifier.get("value") != posting_id
                ):
                    continue
            elif "Organization" in types:
                org = item
            found = organization_link(org, key)
            if found:
                return found
    return None


def _walk(data: object) -> Iterable[dict[str, Any]]:
    if isinstance(data, dict):
        yield data
        graph = data.get("@graph")
        if isinstance(graph, list):
            for item in graph:
                yield from _walk(item)
    elif isinstance(data, list):
        for item in data:
            yield from _walk(item)


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True
