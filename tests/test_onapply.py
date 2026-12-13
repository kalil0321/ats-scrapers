from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, JobLocation
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import OnapplyScraper
from ats_scrapers.scrapers.base import ScraperRegistry

SITE = "https://acme.onapply.de"
FEED = f"{SITE}/feed/render.html?format=json"


def _kind(name: str, label: str) -> dict[str, str]:
    return {"name": name, "name_de-DE": label, "name_en-US": name}


def _place(name: str, locality: str, region: str, country: str) -> dict[str, str]:
    return {
        "name": name, "name_de-DE": name, "locality": locality, "sublocality": "",
        "region": region, "country": "Deutschland", "country_en-US": country,
    }


def _listing(job_id: str = "351266", **fields: object) -> dict[str, object]:
    listing: dict[str, object] = {
        "name": "Pflegefachkraft (m/w/d)",
        "employmentTypes": [_kind("fullTime", "Vollzeit"), _kind("partTime", "Teilzeit")],
        "locale": "de-DE",
        "department": "Pflege",
        "department_en-US": "Nursing",
        "deadline": "2027-01-31",
        "city": "Oberhausen Stadtbezirke IV, Deutschland",
        "counter": 0,
        "country": "Deutschland",
        "locations": [
            _place("Oberhausen Stadtbezirke IV, Deutschland", "Oberhausen", "Nordrhein-Westfalen", "Germany"),
        ],
        "link": f"{SITE}/bewerbung/{job_id}.html",
        "linkJobAd": f"{SITE}/details/{job_id}.html",
    }
    listing.update(fields)
    return listing


def _feed(*listings: dict[str, object]) -> dict[str, object]:
    return {"listings": list(listings)}


def _posting(**fields: object) -> str:
    posting = {
        "@context": "http://schema.org/",
        "@type": "JobPosting",
        "hiringOrganization": {"@type": "Organization", "name": "Acme Klinikum GmbH"},
        "datePosted": "2026-11-27T10:02:40+00:00",
        "validThrough": "2027-02-28T00:00:00+00:00",
        "description": "<h1>Karriere</h1> Wir suchen Verstärkung.<ul><li>Pflege</li></ul>",
        "title": "Pflegefachkraft (m/w/d)",
        "employmentType": ["FULL_TIME", "PART_TIME"],
        **fields,
    }
    return (
        '<html lang="de-DE"><head><script type="application/ld+json">'
        f"{json.dumps(posting)}</script></head><body></body></html>"
    )


CLOSED_PAGE = (
    "<html><body><p>Leider ist diese Position nicht mehr zu vergeben.</p>"
    "<a href='/'>Zurück zur Karriereseite</a></body></html>"
)


def test_registry_and_address_resolve_onapply() -> None:
    assert ScraperRegistry.get(ATSType.ONAPPLY) is OnapplyScraper
    for platform in (
        "https://jobboard.onapply.de/listing/351266",
        "https://jobad.onapply.de/details/1.html",
        "https://www.onapply.de/",
    ):
        assert resolve_careers_url(platform) is None
    resolved = resolve_careers_url("https://acme.onapply.de/details/351266.html")
    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.ONAPPLY, "acme")


def test_rejects_a_slug_that_is_not_a_host_label() -> None:
    with pytest.raises(ScraperError):
        OnapplyScraper("evil.com/x")


def test_reads_a_company_from_its_feed(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing()))

    (job,) = OnapplyScraper("Acme", company_name=" Acme  Klinikum ", include_descriptions=False).fetch()

    assert job.global_id == "onapply:351266"
    assert str(job.url) == f"{SITE}/details/351266.html"
    assert str(job.apply_url) == f"{SITE}/bewerbung/351266.html"
    assert (job.title, job.company) == ("Pflegefachkraft (m/w/d)", "Acme Klinikum")
    assert job.location == "Oberhausen Stadtbezirke IV, Deutschland"
    assert job.locations == [JobLocation(
        label="Oberhausen Stadtbezirke IV, Deutschland",
        city="Oberhausen", region="Nordrhein-Westfalen", country_iso="DE",
    )]
    assert job.country_iso == "DE"
    assert job.department == "Pflege"
    assert (job.employment_type, job.engagement_type) == (None, None)
    assert job.commitment == "Vollzeit | Teilzeit"
    assert job.application_deadline == datetime(2027, 1, 31, tzinfo=UTC)
    assert job.language == "de"
    assert job.description is None
    assert len(httpx_mock.get_requests()) == 1


def test_a_company_without_a_name_is_named_by_its_site(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing()))

    (job,) = OnapplyScraper("acme", include_descriptions=False).fetch()

    assert job.company == "acme"


@pytest.mark.parametrize(
    ("kinds", "employment", "engagement"),
    [
        (["fullTime"], "FULL_TIME", None),
        (["partTime"], "PART_TIME", None),
        (["fullTime", "partTime"], None, None),
        (["fullTime", "apprenticeship"], None, "apprenticeship"),
        (["dualStudy"], None, "apprenticeship"),
        (["internship"], "INTERN", "internship"),
        (["workingStudent", "partTime"], "INTERN", "internship"),
        (["finalAssignment"], "INTERN", "internship"),
        (["freelancer"], "CONTRACT", "independent_contractor"),
        (["minijob"], None, None),
        (["voluntarySocialYear"], None, None),
        ([], None, None),
    ],
)
def test_reads_the_kinds_of_work(
    httpx_mock, kinds: list[str], employment: str | None, engagement: str | None,
) -> None:
    listing = _listing(employmentTypes=[_kind(kind, kind) for kind in kinds])
    httpx_mock.add_response(url=FEED, json=_feed(listing))

    (job,) = OnapplyScraper("acme", include_descriptions=False).fetch()

    assert (job.employment_type, job.engagement_type) == (employment, engagement)


def test_a_job_in_several_countries_takes_the_first_places_country(httpx_mock) -> None:
    listing = _listing(
        city="Mehrere Standorte",
        locations=[
            _place("Hamburg, Deutschland", "Hamburg", "Hamburg", "Germany"),
            _place("Zürich, Schweiz", "Zürich", "Zürich", "Switzerland"),
            _place("Hamburg, Deutschland", "Hamburg", "Hamburg", "Germany"),
        ],
    )
    httpx_mock.add_response(url=FEED, json=_feed(listing))

    (job,) = OnapplyScraper("acme", include_descriptions=False).fetch()

    assert job.location == "Hamburg, Deutschland; Zürich, Schweiz"
    assert [(place.city, place.country_iso) for place in job.locations or []] == [
        ("Hamburg", "DE"), ("Zürich", "CH"),
    ]
    assert job.country_iso == "DE"


def test_keeps_a_job_once_and_skips_jobs_of_other_sites(httpx_mock) -> None:
    other = _listing("2", linkJobAd="https://other.onapply.de/details/2.html")
    elsewhere = _listing("3", linkJobAd="https://evil.example/details/3.html")
    untitled = _listing("4", name="  ")
    httpx_mock.add_response(url=FEED, json=_feed(_listing(), _listing(), other, elsewhere, untitled))

    jobs = OnapplyScraper("acme", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["351266"]


@pytest.mark.parametrize(
    "title",
    [
        "Initiativbewerbung", "INITIATIVBEWERBUNGEN (m/w/d)", "Initiativ-Bewerbung kaufmännisch",
        "Initiativ bewerben", "Initiative Bewerbungen 2026", "Initiativstelle – Elektroniker (m/w/d)",
        "Pflegefachkraft (m/w/d) - Initiativbewerbung", "Initiativ", "Open application",
        "Open application - Vertrieb",
    ],
)
def test_leaves_out_open_applications(httpx_mock, title: str) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing("1", name=title), _listing("2")))

    jobs = OnapplyScraper("acme", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["2"]


def test_a_company_with_only_an_open_application_has_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing("1", name="Initiativbewerbung")))

    assert OnapplyScraper("acme").fetch() == []


@pytest.mark.parametrize(
    "title", ["Referent für Bürgerinitiativen (m/w/d)", "Open Application Security Engineer (m/w/d)"],
)
def test_a_job_named_like_an_open_application_is_a_job(httpx_mock, title: str) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing(name=title)))

    assert len(OnapplyScraper("acme", include_descriptions=False).fetch()) == 1


def test_an_apply_link_elsewhere_is_replaced_by_the_job_page(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing(link="https://evil.example/bewerbung/351266.html")))

    (job,) = OnapplyScraper("acme", include_descriptions=False).fetch()

    assert str(job.apply_url) == f"{SITE}/details/351266.html"


@pytest.mark.parametrize("feed", [{"listings": []}, []])
def test_an_empty_feed_is_an_empty_company(httpx_mock, feed: object) -> None:
    httpx_mock.add_response(url=FEED, json=feed)

    assert OnapplyScraper("acme").fetch() == []


def test_reads_a_job_on_the_platforms_shared_host(httpx_mock) -> None:
    shared = "https://jobad.onapply.de"
    listing = _listing(
        "325049", link=f"{shared}/bewerbung/325049.html", linkJobAd=f"{shared}/details/325049.html",
        city="München, Deutschland | Krailling, Deutschland",
    )
    httpx_mock.add_response(url=FEED, json=_feed(listing))
    httpx_mock.add_response(url=f"{shared}/details/325049.html", text=_posting())
    scraper = OnapplyScraper("acme", include_descriptions=False)

    (job,) = scraper.fetch()
    detail = scraper.get_details(job)

    assert str(job.url) == f"{shared}/details/325049.html"
    assert str(job.apply_url) == f"{shared}/bewerbung/325049.html"
    assert job.location == "München, Deutschland | Krailling, Deutschland"
    assert detail.company == "Acme Klinikum GmbH"


def test_a_feed_whose_jobs_cannot_be_read_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing(linkJobAd="https://acme.onapply.de/jobs/1")))

    with pytest.raises(ScraperError, match="none could be read"):
        OnapplyScraper("acme").fetch()


def test_an_unknown_company_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, status_code=404, text="<html>Oops</html>")

    with pytest.raises(CompanyNotFoundError):
        OnapplyScraper("acme").fetch()


@pytest.mark.parametrize(
    ("status", "headers", "body", "message"),
    [
        (302, {"location": "https://acme.example/jobs"}, "", "moved"),
        (200, {}, "<html>maintenance</html>", "not JSON"),
        (200, {"content-type": "application/json"}, '{"jobs": []}', "unrecognized feed"),
        (200, {"content-type": "application/json"}, '[{"name": "Koch"}]', "unrecognized feed"),
    ],
)
def test_a_feed_that_is_not_a_job_list_fails(
    httpx_mock, status: int, headers: dict[str, str], body: str, message: str,
) -> None:
    httpx_mock.add_response(url=FEED, status_code=status, headers=headers, text=body)

    with pytest.raises(ScraperError, match=message):
        OnapplyScraper("acme").fetch()


def test_reads_the_description_from_the_job_page(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing(deadline=None)))
    httpx_mock.add_response(url=f"{SITE}/details/351266.html", text=_posting())

    (job,) = OnapplyScraper("acme", company_name="Acme").fetch()

    assert job.description == "Karriere\nWir suchen Verstärkung.\nPflege"
    assert job.posted_at == datetime(2026, 11, 27, 10, 2, 40, tzinfo=UTC)
    assert job.application_deadline == datetime(2027, 2, 28, tzinfo=UTC)
    assert job.company == "Acme Klinikum GmbH"


def test_the_feed_deadline_wins_over_the_page(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing()))
    httpx_mock.add_response(url=f"{SITE}/details/351266.html", text=_posting())

    (job,) = OnapplyScraper("acme").fetch()

    assert job.application_deadline == datetime(2027, 1, 31, tzinfo=UTC)


def test_a_job_page_that_cannot_be_read_leaves_the_job_as_listed(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing(), _listing("2")))
    httpx_mock.add_response(url=f"{SITE}/details/351266.html", text=CLOSED_PAGE)
    httpx_mock.add_response(url=f"{SITE}/details/2.html", status_code=404)

    jobs = OnapplyScraper("acme", company_name="Acme").fetch()

    assert [(job.description, job.posted_at, job.company) for job in jobs] == [
        (None, None, "Acme"), (None, None, "Acme"),
    ]


@pytest.mark.parametrize("status", [403, 429, 503])
def test_a_job_page_refused_or_down_leaves_the_job_as_listed(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing(), _listing("2")))
    httpx_mock.add_response(url=f"{SITE}/details/351266.html", status_code=status, is_reusable=True)
    httpx_mock.add_response(url=f"{SITE}/details/2.html", text=_posting())

    first, second = OnapplyScraper("acme", company_name="Acme").fetch()

    assert (first.description, first.company) == (None, "Acme")
    assert second.description == "Karriere\nWir suchen Verstärkung.\nPflege"


def test_get_description_is_none_when_the_page_cannot_be_read(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing()))
    scraper = OnapplyScraper("acme", include_descriptions=False)
    (job,) = scraper.fetch()
    httpx_mock.add_response(url=str(job.url), status_code=503, is_reusable=True)

    assert scraper.get_description(job) is None


def test_a_malformed_posting_leaves_the_job_as_listed(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing()))
    httpx_mock.add_response(url=f"{SITE}/details/351266.html", text=_posting(hiringOrganization={"name": 7}, datePosted=["x"]))

    (job,) = OnapplyScraper("acme", company_name="Acme").fetch()

    assert job.company == "Acme"


def test_get_description_fills_the_job_from_its_page(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing()))
    scraper = OnapplyScraper("acme", include_descriptions=False)
    (job,) = scraper.fetch()
    httpx_mock.add_response(url=f"{SITE}/details/351266.html", text=_posting())

    assert scraper.get_description(job) == "Karriere\nWir suchen Verstärkung.\nPflege"
    assert job.company == "Acme Klinikum GmbH"
    assert job.posted_at == datetime(2026, 11, 27, 10, 2, 40, tzinfo=UTC)


def test_get_details_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing()))
    scraper = OnapplyScraper("acme", include_descriptions=False)
    (job,) = scraper.fetch()
    httpx_mock.add_response(url=f"{SITE}/details/351266.html", text=_posting())

    detail = scraper.get_details(job)

    assert detail is not job
    assert job.description is None
    assert detail.description == "Karriere\nWir suchen Verstärkung.\nPflege"
    assert detail.company == "Acme Klinikum GmbH"
    assert detail.department == "Pflege"


def test_get_details_reports_a_closed_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing()))
    scraper = OnapplyScraper("acme", include_descriptions=False)
    (job,) = scraper.fetch()
    httpx_mock.add_response(url=f"{SITE}/details/351266.html", text=CLOSED_PAGE)

    with pytest.raises(PostingClosedError):
        scraper.get_details(job)


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (404, "Not Found", 404),
        (429, "Too Many Requests", 429),
        (200, "<html>Wartung</html>", 200),
        (200, _posting(title=""), 200),
    ],
)
def test_get_details_reports_an_answer_that_is_not_the_posting(
    httpx_mock, status: int, body: str, expected: int,
) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing()))
    scraper = OnapplyScraper("acme", include_descriptions=False)
    (job,) = scraper.fetch()
    httpx_mock.add_response(url=f"{SITE}/details/351266.html", status_code=status, text=body)

    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(job)

    assert raised.value.status_code == expected


def test_get_details_reads_no_page_of_another_site(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, json=_feed(_listing()))
    scraper = OnapplyScraper("acme", include_descriptions=False)
    (job,) = scraper.fetch()
    other = job.model_copy(update={"url": "https://other.onapply.de/details/351266.html"})

    with pytest.raises(DetailFetchError):
        scraper.get_details(other)

    assert len(httpx_mock.get_requests()) == 1
