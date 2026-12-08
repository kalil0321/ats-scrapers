from __future__ import annotations

import html
import json
import logging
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
from ats_scrapers.scrapers import JobtoolzScraper, jobtoolz
from ats_scrapers.scrapers.base import ScraperRegistry

HOST = "jobs.dstny.be"
SITE = f"https://{HOST}"
JOB = f"{SITE}/en/key-account-manager"


def _item(job_id: int, title: str, slug: str, *, lang: str = "en", location: str = "Zaventem",
          types: list[str] | None = None, label: str = "Full-time") -> dict[str, object]:
    return {
        "id": job_id,
        "title": title,
        "button": "view vacancy",
        "url": f"{SITE}/{lang}/{slug}",
        "image_url": "https://images.jobtoolz.com/assets/companies/1310796430/job-QMYXn8Hc4wKQ2hi.jpg?dpr=1",
        "location": location,
        "types": label,
        "filters": {"filterIds": [], "locationId": 1985259819, "types": ["fulltime"] if types is None else types},
    }


def _list(
    items: list[dict[str, object]] | None, *, languages: tuple[str, ...] = (), name: str = "Dstny",
) -> str:
    """A list page; ``items=None`` for a page whose language has no job list."""
    switch = "".join(f'<li><a href="{SITE}/{lang}" class="block px-16">{lang}</a></li>' for lang in languages)
    data = html.escape(json.dumps(items))
    locations = html.escape(json.dumps([{"id": "", "alias": "All locations"}]))
    jobs = "" if items is None else (
        f'<div x-data="window.jobComponent(\n            {data},\n            999,\n            {locations},\n'
        '            [],\n            []\n        )"><template x-for="(job, index) in items"></template></div>'
    )
    return (
        f"<html><head><title>{name} | Check our vacancies</title></head><body>"
        f'<header id="site__header"><a href="{SITE}"><img alt="{html.escape(name)}" src="logo.jpg"></a>'
        f'<ul>{switch}</ul></header><div id="jobsite-app">{jobs}</div>'
        f'<a href="{SITE}/en/privacy">Privacy</a></body></html>'
    )


def _posting(**fields: object) -> dict[str, object]:
    return {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "datePosted": "2026-11-30",
        "validThrough": "2027-01-31",
        "title": "Key account manager, sales, B2B, telecom",
        "description": "As a Key Account Manager at Dstny, you manage customers.",
        "employmentType": ["FULL_TIME"],
        "hiringOrganization": {"@type": "Organization", "name": "Dstny", "sameAs": "https://dstny.com/"},
        "jobLocationType": "TELECOMMUTE",
        "jobLocation": {"@type": "Place", "address": {
            "@type": "PostalAddress", "streetAddress": "Belgicastraat 17", "addressLocality": "Zaventem",
            "postalCode": "1930", "addressCountry": "BE",
        }},
        **fields,
    }


def _job_page(title: str = "Key Account Manager", **fields: object) -> str:
    sections = (
        '<h3 class="content-title">About the role</h3><section class="wysiwyg-content">'
        "<p>As a Key Account Manager at Dstny, you manage customers.</p></section>"
        '<h3 class="content-title">What you can expect</h3><section class="wysiwyg-content">'
        "<ul><li>A company car</li><li>Meal vouchers</li></ul></section>"
    )
    printed = sections.replace('h3 class="content-title"', 'h2 class="job-print__heading"').replace("</h3>", "</h2>")
    return (
        '<html><head><script type="application/ld+json">'
        f"{json.dumps(_posting(**fields))}</script></head><body>"
        f'<h1 id="job_title" class="font-bold">{title}</h1>'
        '<section id="applications__company-intro" class="w-full wysiwyg-content"><p>At Dstny, we talk.</p></section>'
        f"{sections}"
        '<h3 class="content-title">Download attachment(s)</h3>'
        f'<article class="job-print"><div class="job-print__body">{printed}</div></article>'
        '<div class="wysiwyg-content">We collect your personal data.</div></body></html>'
    )


def _home(httpx_mock, language: str = "en") -> None:
    httpx_mock.add_response(url=f"{SITE}/", status_code=302, headers={"Location": f"{SITE}/{language}"})


def test_registry_and_address_resolve_jobtoolz() -> None:
    assert ScraperRegistry.get(ATSType.JOBTOOLZ) is JobtoolzScraper
    resolved = resolve_careers_url("https://quick.jobtoolz.com/nl/crew-member")
    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.JOBTOOLZ, "quick")
    assert resolve_careers_url("https://app.jobtoolz.com/jobs/2088230149/attachments/x.docx") is None
    for label in jobtoolz.PLATFORM_LABELS:
        assert resolve_careers_url(f"https://{label}.jobtoolz.com/") is None
    assert JobtoolzScraper(resolved.slug).host == "quick.jobtoolz.com"


@pytest.mark.parametrize(
    ("slug", "host"),
    [
        ("jobs.dstny.be", HOST),
        ("https://jobs.dstny.be", HOST),
        ("https://JOBS.dstny.be/en/key-account-manager", HOST),
        ("quick", "quick.jobtoolz.com"),
        ("quick.jobtoolz.com", "quick.jobtoolz.com"),
        # A bare name is a site on Jobtoolz's domain, never a host of its own.
        ("localhost", "localhost.jobtoolz.com"),
    ],
)
def test_reads_the_host_from_the_slug(slug: str, host: str) -> None:
    assert JobtoolzScraper(slug).host == host


@pytest.mark.parametrize(
    "slug",
    [
        "http://jobs.dstny.be",
        "https://jobs.dstny.be:8443",
        "https://user:secret@jobs.dstny.be",
        "https://127.0.0.1",
        "https://169.254.169.254/latest",
        "https://localhost",
        "jobs.local",
        "evil.com/x?y=",
        "jobtoolz.com",
        "www.jobtoolz.com",
        "app",
        "demo.acme.jobtoolz.com",
        "",
    ],
)
def test_refuses_a_slug_that_is_not_a_site(slug: str) -> None:
    with pytest.raises(ScraperError):
        JobtoolzScraper(slug)


def test_reads_every_language_and_keeps_a_job_once(httpx_mock) -> None:
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text=_list([
        _item(1272712890, "Key Account Manager", "key-account-manager", location="Hybrid (Zaventem)"),
        _item(2011710401, " Senior  Software Engineer ", "senior-software-engineer", location="Remotely"),
    ], languages=("en", "nl", "fr", "it")))
    httpx_mock.add_response(url=f"{SITE}/nl", text=_list([
        _item(1272712890, "Key Account Manager", "key-account-manager", lang="nl", location="Hybride (Zaventem)"),
        _item(472361067, "IT support Engineer", "first-line-support-engineer", lang="nl",
              location="Sint-Kruis (Brugge)", types=["fulltime", "parttime"], label="Voltijds, Deeltijds"),
    ], languages=("en", "nl", "fr")))
    httpx_mock.add_response(url=f"{SITE}/fr", text=_list([
        _item(91735971, "Candidature spontanée", "candidature-spontanee", lang="fr"),
    ], languages=("en", "nl", "fr", "it")))
    # A language whose page has no job list publishes none.
    httpx_mock.add_response(url=f"{SITE}/it", text=_list(None, languages=("en", "nl", "fr", "it")))

    first, second, third = JobtoolzScraper(HOST, include_descriptions=False).fetch()

    assert first.global_id == "jobtoolz:1272712890"
    assert str(first.url) == JOB
    assert (first.title, first.company, first.language) == ("Key Account Manager", "Dstny", "en")
    # A remote or hybrid label gives the place only: field jobs carry it too.
    assert (first.location, first.workplace_type, first.is_remote) == ("Zaventem", None, None)
    assert (first.employment_type, first.commitment) == ("FULL_TIME", "Full-time")
    assert first.description is None
    assert (second.title, second.location, second.workplace_type, second.is_remote) == (
        "Senior Software Engineer", None, None, None,
    )
    assert (third.ats_id, third.language, third.location) == ("472361067", "nl", "Sint-Kruis (Brugge)")
    assert (third.employment_type, third.commitment) == (None, "Voltijds, Deeltijds")
    assert len(httpx_mock.get_requests()) == 5


def test_the_catalog_name_comes_first(httpx_mock) -> None:
    _home(httpx_mock, "nl")
    httpx_mock.add_response(url=f"{SITE}/nl", text=_list([_item(1, "Monteur", "monteur", lang="nl")]))

    (job,) = JobtoolzScraper(SITE, company_name=" Dstny  Belgium ", include_descriptions=False).fetch()

    assert job.company == "Dstny Belgium"


def test_an_empty_site_has_no_jobs(httpx_mock) -> None:
    _home(httpx_mock, "nl")
    httpx_mock.add_response(url=f"{SITE}/nl", text=_list([], name="HR Masters"))

    assert JobtoolzScraper(HOST).fetch() == []


def test_a_site_with_only_an_open_application_or_a_copy_is_empty(httpx_mock) -> None:
    _home(httpx_mock, "de")
    httpx_mock.add_response(url=f"{SITE}/de", text=_list([
        _item(7, "Spontane Sollizitatie", "spontane-sollizitationen", lang="de"),
        _item(8, "Copy", "copy", lang="de"),
    ]))

    assert JobtoolzScraper(HOST).fetch() == []


def test_skips_entries_that_are_not_jobs_of_the_site(httpx_mock) -> None:
    other = _item(3, "Elsewhere", "x")
    other["url"] = "https://evil.example/en/x"
    query = _item(4, "With a query", "y")
    query["url"] = f"{SITE}/en/y?ref=1"
    port = _item(7, "Bad port", "p")
    port["url"] = f"https://{HOST}:99999/en/p"
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text=_list([
        _item(1, "Monteur", "monteur"), other, query, port, _item(5, "  ", "blank"),
        {**_item(6, "No number", "z"), "id": "abc"}, "not a job", _item(8, "Copy Copy", "copy-copy"),
        _item(9, "Talent Pool Nederland", "talent-pool"), _item(10, "Let's get in touch!", "get-in-touch"),
    ]))

    jobs = JobtoolzScraper(HOST, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["1"]


def test_a_list_of_unreadable_jobs_fails(httpx_mock) -> None:
    broken = _item(1, "Monteur", "monteur")
    broken["url"] = "http://jobs.dstny.be/en/monteur"
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text=_list([broken]))

    with pytest.raises(ScraperError, match="none could be read"):
        JobtoolzScraper(HOST).fetch()


def test_a_site_that_is_gone_or_moved_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{SITE}/", status_code=404)
    with pytest.raises(CompanyNotFoundError):
        JobtoolzScraper(HOST).fetch()

    httpx_mock.add_response(
        url="https://quick.jobtoolz.com/", status_code=302,
        headers={"Location": "https://jobs.quick.be?fallbackPlaceholder="},
    )
    with pytest.raises(CompanyNotFoundError, match=r"jobs\.quick\.be"):
        JobtoolzScraper("quick").fetch()
    # Nothing is requested on the other host.
    assert [r.url.host for r in httpx_mock.get_requests()] == [HOST, "quick.jobtoolz.com"]

    httpx_mock.add_response(url="https://boplan.jobtoolz.com/", status_code=302, headers={"Location": "https://boplan.jobtoolz.com:99999/nl"})
    with pytest.raises(CompanyNotFoundError):
        JobtoolzScraper("boplan").fetch()


def test_a_redirect_with_a_query_is_not_followed(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{SITE}/", status_code=302, headers={"Location": "/en?page=1"})

    with pytest.raises(ScraperError, match="query"):
        JobtoolzScraper(HOST).fetch()
    assert len(httpx_mock.get_requests()) == 1


def test_a_language_page_that_fails_fails_the_site(httpx_mock) -> None:
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text=_list([_item(1, "Monteur", "monteur")], languages=("nl",)))
    httpx_mock.add_response(url=f"{SITE}/nl", status_code=404)

    with pytest.raises(ScraperError) as raised:
        JobtoolzScraper(HOST).fetch()
    assert not isinstance(raised.value, CompanyNotFoundError)


def test_a_job_list_that_cannot_be_read_fails_the_site(httpx_mock) -> None:
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text=_list([_item(1, "Monteur", "monteur")], languages=("nl",)))
    broken = _list([_item(2, "Lasser", "lasser", lang="nl")], languages=("en",)).replace("[{", "[{,", 1)
    httpx_mock.add_response(url=f"{SITE}/nl", text=broken)

    with pytest.raises(ScraperError, match="cannot be read"):
        JobtoolzScraper(HOST).fetch()


def test_a_page_that_is_not_the_site_fails(httpx_mock) -> None:
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text="<html><body>Maintenance</body></html>")

    with pytest.raises(ScraperError, match="not its site"):
        JobtoolzScraper(HOST).fetch()


def test_a_site_without_a_job_list_in_any_language_fails(httpx_mock) -> None:
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text=_list(None, languages=("en", "nl")))
    httpx_mock.add_response(url=f"{SITE}/nl", text=_list(None, languages=("en", "nl")))

    with pytest.raises(ScraperError, match="no job list"):
        JobtoolzScraper(HOST).fetch()


def test_fills_each_job_from_its_page(httpx_mock) -> None:
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text=_list([
        _item(1272712890, "Key Account Manager", "key-account-manager", location="Hybrid (Zaventem)", types=[]),
    ]))
    httpx_mock.add_response(url=JOB, text=_job_page(baseSalary={
        "@type": "MonetaryAmount", "currency": "EUR",
        "value": {"@type": "QuantitativeValue", "minValue": 2559, "maxValue": None, "unitText": "MONTH"},
    }))

    (job,) = JobtoolzScraper(HOST, company_name="Dstny NV").fetch()

    assert job.description == (
        "About the role\nAs a Key Account Manager at Dstny, you manage customers.\n"
        "What you can expect\nA company car\nMeal vouchers"
    )
    assert job.title == "Key Account Manager"
    assert job.company == "Dstny NV"
    assert str(job.company_website) == "https://dstny.com/"
    assert job.posted_at == datetime(2026, 11, 30, tzinfo=UTC)
    assert job.application_deadline == datetime(2027, 1, 31, tzinfo=UTC)
    assert job.employment_type == "FULL_TIME"
    assert (job.location, job.country_iso, job.workplace_type) == ("Zaventem", "BE", None)
    assert job.locations == [JobLocation(label="Zaventem", city="Zaventem", country_iso="BE")]
    assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period) == (2559, None, "EUR", "MONTH")


def test_a_job_page_that_cannot_be_read_leaves_the_job_as_listed(httpx_mock, caplog) -> None:
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text=_list([
        _item(1, "Monteur", "monteur"), _item(2, "Lasser", "lasser"),
    ]))
    httpx_mock.add_response(url=f"{SITE}/en/monteur", status_code=404, text="<title>404 Page</title>")
    httpx_mock.add_response(url=f"{SITE}/en/lasser", text="<html><body>Nothing here</body></html>")

    with caplog.at_level(logging.WARNING, logger="ats_scrapers.scrapers.jobtoolz"):
        first, second = JobtoolzScraper(HOST).fetch()

    assert (first.title, first.description, second.description) == ("Monteur", None, None)
    assert "HTTP 404" in caplog.text
    assert "has no job" in caplog.text


def test_a_job_page_that_fails_half_way_leaves_the_job_as_listed(httpx_mock) -> None:
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text=_list([_item(1, "Monteur", "monteur", types=[])]))
    httpx_mock.add_response(url=f"{SITE}/en/monteur", text=_job_page(title="Monteur (m/v/x)", employmentType=7))

    (job,) = JobtoolzScraper(HOST).fetch()

    assert (job.title, job.description, job.posted_at) == ("Monteur", None, None)


def test_a_site_without_a_name_takes_the_employer_of_its_jobs(httpx_mock) -> None:
    _home(httpx_mock)
    httpx_mock.add_response(url=f"{SITE}/en", text=_list(
        [_item(1272712890, "Key Account Manager", "key-account-manager")], name="",
    ))
    httpx_mock.add_response(url=JOB, text=_job_page(
        hiringOrganization={"@type": "Organization", "name": "Sirus", "sameAs": "https://example.org"},
    ))

    (job,) = JobtoolzScraper(HOST).fetch()

    assert (job.company, job.company_website) == ("Sirus", None)


def _listed(url: str = JOB):
    job = JobtoolzScraper(HOST)._job(
        {"id": 1272712890, "title": "Key Account Manager", "url": url, "location": "Zaventem",
         "filters": {"types": ["fulltime"]}},
        "Dstny", "en",
    )
    assert job is not None
    return job


def test_get_details_reads_one_job_page(httpx_mock) -> None:
    listed = _listed()
    httpx_mock.add_response(url=JOB, text=_job_page(title="Key Account Manager (m/f/x)"))

    detail = JobtoolzScraper(HOST).get_details(listed)

    assert detail.title == "Key Account Manager (m/f/x)"
    assert detail.description is not None and detail.description.startswith("About the role")
    assert detail.fetched_at is not None
    assert listed.description is None and listed.title == "Key Account Manager"


def test_get_details_keeps_nothing_of_the_place_a_job_left(httpx_mock) -> None:
    listed = _listed().model_copy(update={"country_iso": "BE", "region": "Vlaams-Brabant"})
    moved = {"@type": "Place", "address": {"addressLocality": "Paris", "addressCountry": "FR"}}
    httpx_mock.add_response(url=JOB, text=_job_page(jobLocation=moved))

    detail = JobtoolzScraper(HOST).get_details(listed)

    assert (detail.location, detail.country_iso, detail.region) == ("Paris, FR", "FR", None)
    assert detail.locations == [JobLocation(label="Paris, FR", city="Paris", country_iso="FR")]


def test_get_details_keeps_the_listed_place_when_the_page_names_it(httpx_mock) -> None:
    httpx_mock.add_response(url=JOB, text=_job_page())

    detail = JobtoolzScraper(HOST).get_details(_listed())

    assert (detail.location, detail.country_iso) == ("Zaventem", "BE")


@pytest.mark.parametrize(
    ("label", "towns", "kept"),
    [
        ("Brugge / Gent", ["Gent", "Brugge"], True),
        ("Brugge / Gent", ["Gent"], False),
        ("New York", ["York"], False),
        ("Zaventem", [None], False),
    ],
)
def test_get_details_keeps_a_label_only_for_the_same_towns(httpx_mock, label, towns, kept) -> None:
    listed = _listed().model_copy(update={"location": label})
    places = [{"@type": "Place", "address": {"addressLocality": town, "addressCountry": "BE"}} for town in towns]
    httpx_mock.add_response(url=JOB, text=_job_page(jobLocation=places))

    detail = JobtoolzScraper(HOST).get_details(listed)

    assert (detail.location == label) is kept


def test_get_details_reads_a_country_by_its_name_and_no_single_country_for_several(httpx_mock) -> None:
    listed = _listed().model_copy(update={"location": "Gent, Lille", "country_iso": "BE"})
    places = [
        {"@type": "Place", "address": {"addressLocality": "Gent", "addressCountry": "Belgium"}},
        {"@type": "Place", "address": {"addressLocality": "Lille", "addressCountry": {"@type": "Country", "name": "France"}}},
    ]
    httpx_mock.add_response(url=JOB, text=_job_page(jobLocation=places))

    detail = JobtoolzScraper(HOST).get_details(listed)

    assert [(place.city, place.country_iso) for place in detail.locations or []] == [("Gent", "BE"), ("Lille", "FR")]
    assert detail.country_iso is None


@pytest.mark.parametrize(("country", "code"), [("UK", "GB"), ("Atlantis", None)])
def test_get_details_reads_an_alias_and_no_single_country_with_an_unknown_one(httpx_mock, country, code) -> None:
    listed = _listed().model_copy(update={"location": "Gent, London", "country_iso": "BE"})
    places = [
        {"@type": "Place", "address": {"addressLocality": "Gent", "addressCountry": "BE"}},
        {"@type": "Place", "address": {"addressLocality": "London", "addressCountry": country}},
    ]
    httpx_mock.add_response(url=JOB, text=_job_page(jobLocation=places))

    detail = JobtoolzScraper(HOST).get_details(listed)

    assert [place.country_iso for place in detail.locations or []] == ["BE", code]
    assert detail.country_iso is None


def test_get_details_compares_the_towns_a_job_was_read_with(httpx_mock) -> None:
    read = _listed().model_copy(update={
        "location": "Brussels; Paris",
        "locations": [JobLocation(label="Brussels", city="Brussels"), JobLocation(label="Paris", city="Paris")],
    })
    paris = {"@type": "Place", "address": {"addressLocality": "Paris", "addressCountry": "FR"}}
    httpx_mock.add_response(url=JOB, text=_job_page(jobLocation=paris))

    detail = JobtoolzScraper(HOST).get_details(read)

    assert (detail.location, detail.country_iso) == ("Paris, FR", "FR")


@pytest.mark.parametrize(
    ("status", "error"),
    [(404, PostingClosedError), (410, PostingClosedError), (500, DetailFetchError), (302, DetailFetchError)],
)
def test_get_details_reports_an_answer_that_is_not_the_job(httpx_mock, status: int, error: type) -> None:
    httpx_mock.add_response(url=JOB, status_code=status, headers={"Location": f"{SITE}/en"})

    with pytest.raises(error):
        JobtoolzScraper(HOST).get_details(_listed())


def test_get_details_refuses_a_page_without_the_job_and_another_host(httpx_mock) -> None:
    httpx_mock.add_response(url=JOB, text="<html><body>Hello</body></html>")
    with pytest.raises(DetailFetchError, match="without the job"):
        JobtoolzScraper(HOST).get_details(_listed())

    with pytest.raises(DetailFetchError, match="not a job page"):
        JobtoolzScraper("quick").get_details(_listed())


def test_get_description_fills_the_job_in_place(httpx_mock) -> None:
    listed = _listed()
    httpx_mock.add_response(url=JOB, text=_job_page())

    assert JobtoolzScraper(HOST).get_description(listed) == listed.description
    assert listed.posted_at == datetime(2026, 11, 30, tzinfo=UTC)

    closed = _listed(f"{SITE}/en/closed")
    httpx_mock.add_response(url=f"{SITE}/en/closed", status_code=404)
    assert JobtoolzScraper(HOST).get_description(closed) is None
