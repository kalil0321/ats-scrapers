from __future__ import annotations

import html
import json
from datetime import UTC, datetime

import pytest

import ats_scrapers.scrapers._throttle as throttle_module
import ats_scrapers.scrapers.brassring as brassring
from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import BrassRingScraper
from ats_scrapers.scrapers.base import ScraperRegistry

HOME = "https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=25307&siteid=5238"
SEARCH = brassring.SEARCH_URL.format(host=brassring.HOST)
LINK = (
    "https://sjobs.brassring.com/TGnewUI/Search/home/HomeWithPreLoad"
    "?partnerid=25307&siteid=5238&PageType=JobDetails&jobid={job}"
)


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(brassring, "REQUEST_INTERVAL", 0.0)


def _settings(**overrides: object) -> dict[str, object]:
    settings: dict[str, object] = {
        "HotJobs": {"Job": []},
        "TotalCount": 2,
        "KeywordCustomSolrFields": "",
        "LocationCustomSolrFields": "Location,FORMTEXT2,FORMTEXT13,FORMTEXT14",
        "JobFieldsToDisplay": {
            "Position1": "LastUpdated",
            "JobTitle": "formtext10",
            "Position3": ["formtext13", "formtext6", "formtext14"],
            "Summary": "jobdescription",
        },
    }
    settings.update(overrides)
    return settings


def _home(settings: dict[str, object] | None = None) -> str:
    value = html.escape(json.dumps(settings if settings is not None else _settings()), quote=True)
    return (
        "<html><body>"
        f'<input id="searchResults" type="hidden" value="{value}" />'
        '<input id="CookieValue" type="hidden" value="^91pup2&#43;session" />'
        '<input name="__RequestVerificationToken" type="hidden" value="token-1" />'
        "</body></html>"
    )


def _job(job: str, **answers: str) -> dict[str, object]:
    values = {
        "reqid": job,
        "jobtitle": "Construction Manager",
        "formtext10": "Construction Manager, Major Strategic Projects",
        "formtext13": "Gary ",
        "formtext14": "Indiana",
        "formtext6": "US-Exempt",
        "department": "Engineering",
        "lastupdated": "15-Dec-2026",
        "jobdescription": "<p>Lead <strong>projects</strong>.</p><ul><li>Safety first</li></ul>",
        **answers,
    }
    return {
        "Questions": [{"QuestionName": k, "Value": v} for k, v in values.items()],
        "Link": LINK.format(job=job),
    }


def _search(jobs: list[dict[str, object]], total: int) -> dict[str, object]:
    return {"Jobs": {"Job": jobs}, "JobsCount": total, "PageSize": 0}


def test_registry_and_addresses_resolve_brassring() -> None:
    assert ScraperRegistry.get(ATSType.BRASSRING) is BrassRingScraper
    for url in (
        HOME,
        "https://sjobs.brassring.com/TGNewUI/Search/Home/Home?PartnerId=25307&SiteId=5238#home",
        LINK.format(job="3401675"),
    ):
        resolved = resolve_careers_url(url)
        assert resolved is not None
        assert (resolved.ats, resolved.slug) == (ATSType.BRASSRING, "25307/5238")
    for url in ("https://sjobs.brassring.com/", "https://sjobs.brassring.com/x?partnerid=a&siteid=1"):
        assert resolve_careers_url(url) is None


@pytest.mark.parametrize("slug", ["25307/5238", " 25307/5238 ", HOME, "sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=25307&siteid=5238"])
def test_reads_the_partner_and_site_from_a_slug(slug: str) -> None:
    scraper = BrassRingScraper(slug)
    assert scraper.company_slug == "25307/5238"
    assert scraper.home_url == HOME


@pytest.mark.parametrize("slug", ["", "25307", "25307/", "a/5238", "https://evil.com/?partnerid=1&siteid=2"])
def test_rejects_a_slug_that_names_no_site(slug: str) -> None:
    with pytest.raises(ScraperError):
        BrassRingScraper(slug)


def test_reads_every_search_page(httpx_mock) -> None:
    first = [_job(str(3_400_000 + n)) for n in range(brassring.PAGE_SIZE)]
    httpx_mock.add_response(url=HOME, text=_home())
    httpx_mock.add_response(
        url=SEARCH, method="POST", json=_search(first, 52),
    )
    httpx_mock.add_response(
        url=SEARCH, method="POST",
        json=_search([_job("3500001", autoreq="59666BR"), _job("3400000")], 52),
    )

    jobs = BrassRingScraper("25307/5238", company_name="U.S. Steel").fetch()

    assert len(jobs) == 51
    job = jobs[0]
    assert job.global_id == "brassring:25307/3400000"
    assert str(job.url) == LINK.format(job="3400000")
    assert (job.title, job.company) == ("Construction Manager, Major Strategic Projects", "U.S. Steel")
    assert (job.location, job.department, job.requisition_id) == ("Gary, Indiana", "Engineering", "3400000")
    assert job.source_updated_at == datetime(2026, 12, 15, tzinfo=UTC)
    assert job.description == "Lead projects.\nSafety first"
    assert jobs[-1].requisition_id == "59666BR"
    requests = httpx_mock.get_requests()
    assert len(requests) == 3
    sent = [json.loads(request.content) for request in requests[1:]]
    assert [body["pageNumber"] for body in sent] == [1, 2]
    assert sent[0]["partnerId"] == "25307" and sent[0]["siteId"] == "5238"
    assert sent[0]["encryptedSessionValue"] == "^91pup2+session"
    assert sent[0]["locationCustomSolrFields"] == "Location,FORMTEXT2,FORMTEXT13,FORMTEXT14"
    assert requests[1].headers["RFT"] == "token-1"


def test_a_site_without_a_location_search_takes_the_fields_it_shows(httpx_mock) -> None:
    settings = _settings(
        LocationCustomSolrFields=None,
        JobFieldsToDisplay={
            "JobTitle": "jobtitle", "Position3": ["formtext8", "formtext10", "department"], "Summary": "formtext3",
        },
    )
    httpx_mock.add_response(url=HOME, text=_home(settings))
    httpx_mock.add_response(
        url=SEARCH, method="POST",
        json=_search([_job(
            "3403194", jobtitle="Research &amp; Development Supervisor", formtext8="Becej ", formtext10="Serbia",
            formtext3="<p>Supervise the line.</p>", jobdescription="",
        )], 1),
    )

    [job] = BrassRingScraper("25307/5238").fetch()

    assert (job.title, job.company) == ("Research & Development Supervisor", "25307/5238")
    assert (job.location, job.country_iso) == ("Becej, Serbia", "RS")
    assert job.locations is not None and job.locations[0].country_iso == "RS"
    assert job.description == "Supervise the line."


def test_descriptions_can_be_left_out(httpx_mock) -> None:
    httpx_mock.add_response(url=HOME, text=_home())
    httpx_mock.add_response(url=SEARCH, method="POST", json=_search([_job("1")], 1))

    [job] = BrassRingScraper("25307/5238", include_descriptions=False).fetch()

    assert job.description is None


def test_a_page_without_a_job_search_is_an_error(httpx_mock) -> None:
    httpx_mock.add_response(url=HOME, text="<html><title>Error</title></html>")

    with pytest.raises(ScraperError, match="no job search"):
        BrassRingScraper("25307/5238").fetch()


def test_requests_start_a_second_apart(httpx_mock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(brassring, "REQUEST_INTERVAL", 1.0)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(throttle_module.asyncio, "sleep", sleep)
    httpx_mock.add_response(url=HOME, text=_home())
    httpx_mock.add_response(url=SEARCH, method="POST", json=_search([_job("1")], 1))

    BrassRingScraper("25307/5238").fetch()

    assert len(waits) == 1 and waits[0] == pytest.approx(1.0, abs=0.2)


OWN_HOME = "https://jobs.example.com/TGnewUI/Search/Home/Home?partnerid=25307&siteid=5238"
OWN_SEARCH = brassring.SEARCH_URL.format(host="jobs.example.com")
OWN_LINK = LINK.replace("sjobs.brassring.com", "jobs.example.com")


def test_follows_a_site_to_its_own_domain(httpx_mock) -> None:
    linked, unlinked = _job("1"), _job("2")
    linked["Link"] = OWN_LINK.format(job="1")
    unlinked.pop("Link")
    httpx_mock.add_response(url=HOME, status_code=301, headers={"Location": OWN_HOME})
    httpx_mock.add_response(url=OWN_HOME, text=_home())
    httpx_mock.add_response(url=OWN_SEARCH, method="POST", json=_search([linked, unlinked], 2))

    jobs = BrassRingScraper("25307/5238").fetch()

    assert [str(job.url) for job in jobs] == [OWN_LINK.format(job="1"), OWN_LINK.format(job="2")]
    search = httpx_mock.get_requests()[-1]
    assert search.headers["Referer"] == OWN_HOME


@pytest.mark.parametrize(
    "moved_to",
    [
        "https://jobs.example.com/careers",
        "https://jobs.example.com/TGnewUI/Search/Home/Home?partnerid=25307&siteid=9999",
        "http://jobs.example.com/TGnewUI/Search/Home/Home?partnerid=25307&siteid=5238",
    ],
)
def test_a_search_page_moved_anywhere_else_is_an_error(httpx_mock, moved_to: str) -> None:
    httpx_mock.add_response(url=HOME, status_code=301, headers={"Location": moved_to})
    httpx_mock.add_response(url=moved_to, text=_home())

    with pytest.raises(ScraperError, match="moved to"):
        BrassRingScraper("25307/5238").fetch()


def test_a_search_that_lists_none_of_the_counted_openings_is_an_error(httpx_mock) -> None:
    httpx_mock.add_response(url=HOME, text=_home())
    httpx_mock.add_response(url=SEARCH, method="POST", json=_search([], 0))

    with pytest.raises(ScraperError, match="counts 2 openings"):
        BrassRingScraper("25307/5238").fetch()


def test_a_site_without_openings_reads_empty(httpx_mock) -> None:
    httpx_mock.add_response(url=HOME, text=_home(_settings(TotalCount=0)))
    httpx_mock.add_response(url=SEARCH, method="POST", json=_search([], 0))

    assert BrassRingScraper("25307/5238").fetch() == []


@pytest.mark.parametrize(
    ("label", "country"),
    [
        ("Gary, Indiana, United States", "US"),
        ("United States - New York", "US"),
        ("United States - New Jersey, United States - New York", "US"),
        ("Switzerland - Zürich", "CH"),
        ("Switzerland - Zürich, United Kingdom", None),
        ("Switzerland - Zürich, United Kingdom - London", None),
        ("Georgia - Atlanta", None),
        ("Remote - Anywhere", None),
        ("Paris - La Défense, France", "FR"),
        ("Mainland China", None),
    ],
)
def test_reads_the_country_of_a_place_written_either_way(label: str, country: str | None) -> None:
    assert brassring._label_country(label) == country
