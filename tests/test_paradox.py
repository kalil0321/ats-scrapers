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
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import ParadoxScraper
from ats_scrapers.scrapers.base import ScraperRegistry

SITE = "https://careers.amctheatres.com"
INDEX = f"{SITE}/sitemap.xml"
JOBS_EN = f"{SITE}/sitemap-ab6df086-en.xml"
JOBS_FR = f"{SITE}/sitemap-ab6df086-fr-ca.xml"
CONTENT = f"{SITE}/sitemap-content.xml"
PAGE_A = f"{SITE}/bartender/job/P1-2025610-7"
PAGE_B = f"{SITE}/analyst-paid-media/job/P1-7839250-1"
PAGE_COPY = f"{SITE}/environmental-driver/job/56846E552EC1A7A1D94D5A695CB27A04"
APPLY_A = "https://olivia.paradox.ai/co/AMCTheatres/Job?job_id=P1-2025610-7&posting_type=1"
LASTMOD = "2026-12-12T15:12:43.016834+00:00"
ROBOTS = f"{SITE}/robots.txt"


@pytest.fixture(autouse=True)
def _robots(request, httpx_mock) -> None:
    # Tests about robots.txt serve their own.
    if "robots" not in request.node.name:
        httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nDisallow: /api/\n", is_optional=True, is_reusable=True)


def _index(*sitemaps: str) -> str:
    entries = "".join(f"<sitemap><loc>{url}</loc></sitemap>" for url in sitemaps)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</sitemapindex>'
    )


def _urlset(*urls: str, lastmod: str | None = LASTMOD) -> str:
    changed = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
    entries = "".join(f"\n  <url>\n    <loc>{url}</loc>\n    {changed}\n  </url>" for url in urls)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}\n</urlset>'
    )


def _page(
    posting_id: str = "P1-2025610-7", *, apply: str | None = APPLY_A, button: bool = False, chat: bool = False,
    **fields: object,
) -> str:
    posting = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "url": f"{SITE}/bartender/job/{posting_id}",
        "directApply": True,
        "title": "Bartender",
        "description": "<p>Bring energy to the AMC experience.</p><ul><li>FREE movies</li></ul>",
        "identifier": {"@type": "PropertyValue", "name": "Job ID", "value": posting_id},
        "datePosted": "2026-12-12T15:12:43.016834+00:00",
        "employmentType": ["PART_TIME"],
        "hiringOrganization": {"@type": "Organization", "name": "AMC Theatres", "sameAs": "https://www.amctheatres.com/"},
        "jobLocation": [{
            "@type": "Place",
            "address": {
                "@type": "PostalAddress", "streetAddress": "2315 North Federal Hwy", "addressLocality": "Pompano Beach",
                "addressRegion": "FL", "postalCode": "33062", "addressCountry": "US",
            },
        }],
        **fields,
    }
    if apply is None:
        link = '<a target="_blank" class="ApplyButton CustomTop apply-button">Apply Now</a>' if chat else ""
    elif button:
        link = f'<button data-href="{apply.replace("&", "&amp;")}" class="button ApplyButton">Apply Now</button>'
    else:
        link = f'<a href="{apply.replace("&", "&amp;")}" aria-label="Apply for this position">Apply Now</a>'
    return (
        "<!DOCTYPE html><html><head><title>Bartender</title>"
        f'<script type="application/ld+json">{json.dumps(posting)}</script></head>'
        '<body><a href="https://olivia.paradox.ai/co/AMCTheatres/TalentCommunity">Join our talent community</a>'
        '<a href="https://www.amctheatres.com/">AMC</a>'
        f"{link}<script>window.oliviaChatBaseUrl = 'https://olivia.paradox.ai';</script></body></html>"
    )


def _site(httpx_mock, *pages: str) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(CONTENT, JOBS_EN))
    httpx_mock.add_response(url=JOBS_EN, text=_urlset(*pages))


def test_registry_has_paradox_and_no_address_resolves_to_it() -> None:
    assert ScraperRegistry.get(ATSType.PARADOX) is ParadoxScraper
    # A site on an employer's own host cannot be told from its address.
    assert resolve_careers_url(PAGE_A) is None


@pytest.mark.parametrize("slug", [SITE, "careers.amctheatres.com", f"{PAGE_A}?x=1", "HTTPS://Careers.AMCTheatres.com/"])
def test_takes_a_site_address_or_host(slug: str) -> None:
    scraper = ParadoxScraper(slug)

    assert scraper.host == "careers.amctheatres.com"
    assert scraper.company_slug == SITE


@pytest.mark.parametrize(
    "slug",
    [
        "", "http://careers.amctheatres.com", "https://careers.amctheatres.com:8443", "https://user:pass@careers.x.com",
        "https://127.0.0.1", "https://[::1]", "localhost", "https://olivia.paradox.ai", "cdn.sites.paradox.ai",
        "https://paradox.ai",
    ],
)
def test_refuses_an_address_that_is_not_an_employer_site(slug: str) -> None:
    with pytest.raises(ScraperError):
        ParadoxScraper(slug)


def test_reads_the_postings_of_every_job_sitemap(httpx_mock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(CONTENT, JOBS_EN, JOBS_FR))
    httpx_mock.add_response(url=JOBS_EN, text=_urlset(PAGE_A))
    httpx_mock.add_response(url=JOBS_FR, text=_urlset(PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(
        url=PAGE_B,
        text=_page(
            "P1-7839250-1", apply="https://olivia.paradox.ai/co/AMCTheatres/Job?job_id=P1-7839250-1_4",
            button=True, title="Analyst,  Paid Media", employmentType=["FULL_TIME", "PART_TIME"],
            jobLocationType="TELECOMMUTE", hiringOrganization={"name": "AMC Entertainment"},
        ),
    )

    first, second = ParadoxScraper(SITE).fetch()

    assert first.global_id == "paradox:careers.amctheatres.com:P1-2025610-7"
    assert str(first.url) == PAGE_A
    assert first.title == "Bartender"
    assert first.company == "AMC Theatres"
    assert first.description == "Bring energy to the AMC experience.\nFREE movies"
    assert first.posted_at == datetime(2026, 12, 12, 15, 12, 43, 16834, tzinfo=UTC)
    assert first.source_updated_at == datetime(2026, 12, 12, 15, 12, 43, 16834, tzinfo=UTC)
    assert first.employment_type == "PART_TIME"
    assert first.requisition_id == "P1-2025610-7"
    assert str(first.apply_url) == APPLY_A
    assert (first.location, first.country_iso, first.is_remote) == ("Pompano Beach, FL, US", "US", None)
    assert first.locations == [JobLocation(label="Pompano Beach, FL, US", city="Pompano Beach", region="FL", country_iso="US")]
    assert (second.title, second.employment_type, second.is_remote) == ("Analyst, Paid Media", None, True)
    # The page's apply button counts as a link, its suffix after "_" included.
    assert str(second.apply_url).endswith("job_id=P1-7839250-1_4")
    assert second.company == "AMC Entertainment"


def test_a_name_given_by_the_caller_names_every_posting(httpx_mock) -> None:
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, text=_page())

    (job,) = ParadoxScraper(SITE, company_name="AMC  Theatres Inc.").fetch()

    assert job.company == "AMC Theatres Inc."


def test_leaves_out_postings_that_apply_through_another_ats(httpx_mock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_COPY, PAGE_B)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    workday = "https://wd3.myworkdaysite.com/recruiting/gflenv/Careers/job/Delta/Driver_R41853/apply"
    httpx_mock.add_response(url=PAGE_COPY, text=_page("56846E552EC1A7A1D94D5A695CB27A04", apply=workday))
    # Applying through the chat on the page: the button has no link.
    httpx_mock.add_response(url=PAGE_B, text=_page("P1-7839250-1", apply=None, chat=True))

    jobs = ParadoxScraper(SITE).fetch()

    assert [str(job.url) for job in jobs] == [PAGE_A, PAGE_B]
    assert jobs[1].apply_url is None


def test_reads_apply_buttons_written_with_single_quotes(httpx_mock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_COPY)
    own = _page().replace(f'href="{APPLY_A.replace("&", "&amp;")}" aria-label="Apply for this position"',
                          f"href='{APPLY_A}' aria-label='Apply for this position'")
    workday = "https://wd3.myworkdaysite.com/recruiting/gflenv/Careers/job/Delta/Driver_R41853/apply"
    copy = _page("56846E552EC1A7A1D94D5A695CB27A04", apply=workday).replace(
        f'href="{workday}" aria-label="Apply for this position"', f"href='{workday}' aria-label='Apply for this position'",
    )
    httpx_mock.add_response(url=PAGE_A, text=own)
    httpx_mock.add_response(url=PAGE_COPY, text=copy)

    (job,) = ParadoxScraper(SITE).fetch()

    assert (str(job.url), str(job.apply_url)) == (PAGE_A, APPLY_A)


@pytest.mark.parametrize("country", ["Canada", {"@type": "Country", "name": "Canada"}, "ca"])
def test_reads_a_country_given_by_name_or_code(httpx_mock, country: object) -> None:
    _site(httpx_mock, PAGE_A)
    place = {"@type": "Place", "address": {"addressLocality": "Toronto", "addressRegion": "ON", "addressCountry": country}}
    httpx_mock.add_response(url=PAGE_A, text=_page(jobLocation=[place]))

    (job,) = ParadoxScraper(SITE).fetch()

    assert job.country_iso == "CA"


def test_a_board_whose_pages_mostly_carry_no_posting_fails(httpx_mock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B, PAGE_COPY)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_B, text="<html><body>Down for maintenance</body></html>")
    httpx_mock.add_response(url=PAGE_COPY, text="<html><body>Down for maintenance</body></html>")

    with pytest.raises(ScraperError, match="2 of 3 posting pages carry no posting"):
        ParadoxScraper(SITE).fetch()


def test_a_page_without_a_posting_among_good_ones_is_left_out(httpx_mock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B, PAGE_COPY)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_B, text=_page("P1-7839250-1", apply=None, chat=True))
    httpx_mock.add_response(url=PAGE_COPY, text="<html><body>Oops</body></html>")

    assert [str(job.url) for job in ParadoxScraper(SITE).fetch()] == [PAGE_A, PAGE_B]


def test_only_a_link_for_the_posting_itself_is_its_apply_url(httpx_mock) -> None:
    _site(httpx_mock, PAGE_B)
    httpx_mock.add_response(url=PAGE_B, text=_page("P1-7839250-1", apply=APPLY_A))

    (job,) = ParadoxScraper(SITE).fetch()

    assert job.apply_url is None


def test_a_posting_listed_by_two_searches_or_languages_is_read_once(httpx_mock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS_EN, CONTENT, JOBS_FR, f"{SITE}/sitemap-group-brand-jobs.xml"))
    httpx_mock.add_response(url=JOBS_EN, text=_urlset(PAGE_A, "https://other.example.com/x/job/1"))
    httpx_mock.add_response(url=JOBS_FR, text=_urlset(f"{SITE}/fr/barman/job/P1-2025610-7", PAGE_A, f"{SITE}/about-us"))
    httpx_mock.add_response(url=PAGE_A, text=_page())

    (job,) = ParadoxScraper(SITE).fetch()

    assert str(job.url) == PAGE_A


def test_reads_an_address_with_letters_outside_ascii(httpx_mock) -> None:
    page = f"{SITE}/fr/gestionnaire-fidélisation/job/P1-2025610-7"
    encoded = f"{SITE}/fr/gestionnaire-fid%C3%A9lisation/job/P1-2025610-7"
    _site(httpx_mock, page)
    httpx_mock.add_response(url=encoded, text=_page())

    (job,) = ParadoxScraper(SITE).fetch()

    assert str(job.url) == encoded


def test_reads_posting_data_with_raw_line_breaks_in_its_strings(httpx_mock) -> None:
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, text=_page().replace("Bring energy", "Bring\nenergy"))

    (job,) = ParadoxScraper(SITE).fetch()

    # Strict JSON refuses the raw line break; inside the HTML it is a space.
    assert job.description == "Bring energy to the AMC experience.\nFREE movies"


def test_without_descriptions_the_pages_are_still_read(httpx_mock) -> None:
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, text=_page())

    (job,) = ParadoxScraper(SITE, include_descriptions=False).fetch()

    assert (job.title, job.description) == ("Bartender", None)


def test_known_postings_are_not_read_again_until_they_change(httpx_mock) -> None:
    known: dict[str, Job] = {}
    _site(httpx_mock, PAGE_A, PAGE_COPY)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_COPY, text=_page("56846E552EC1A7A1D94D5A695CB27A04", apply="https://boards.greenhouse.io/x/jobs/1"))
    (first,) = ParadoxScraper(SITE, known=known).fetch()
    assert sorted(known) == sorted([PAGE_A, PAGE_COPY])
    assert known[PAGE_COPY].raw == {"left_out": "applies through boards.greenhouse.io"}

    httpx_mock.add_response(url=INDEX, text=_index(JOBS_EN))
    httpx_mock.add_response(url=JOBS_EN, text=_urlset(PAGE_A, PAGE_COPY))
    (again,) = ParadoxScraper(SITE, known=known).fetch()
    assert again.title == first.title
    assert [str(r.url) for r in httpx_mock.get_requests() if r.url.path != "/robots.txt"][4:] == [INDEX, JOBS_EN]

    httpx_mock.add_response(url=INDEX, text=_index(JOBS_EN))
    httpx_mock.add_response(url=JOBS_EN, text=_urlset(PAGE_A, lastmod="2026-12-13T02:37:10+00:00"))
    httpx_mock.add_response(url=PAGE_A, text=_page(title="Lead Bartender"))
    (changed,) = ParadoxScraper(SITE, known=known).fetch()
    assert changed.title == "Lead Bartender"


def test_a_closed_or_moved_posting_is_left_out(httpx_mock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B)
    httpx_mock.add_response(url=PAGE_A, status_code=404)
    httpx_mock.add_response(url=PAGE_B, status_code=301, headers={"Location": f"{SITE}/jobs"})

    assert ParadoxScraper(SITE).fetch() == []


def test_a_site_that_refuses_the_reader_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=INDEX, status_code=403, text="<html>403 Forbidden</html>")

    with pytest.raises(ScraperError):
        ParadoxScraper(SITE).fetch()


def test_a_site_whose_sitemap_redirects_elsewhere_is_gone(httpx_mock) -> None:
    httpx_mock.add_response(url=INDEX, status_code=301, headers={"Location": "https://www.amctheatres.com/"})

    with pytest.raises(CompanyNotFoundError):
        ParadoxScraper(SITE).fetch()


def test_a_cut_sitemap_fails_the_read(httpx_mock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS_EN))
    httpx_mock.add_response(url=JOBS_EN, text=_urlset(PAGE_A)[:-20])

    with pytest.raises(ScraperError, match="not a complete sitemap"):
        ParadoxScraper(SITE).fetch()


def test_a_site_without_job_sitemaps_has_no_postings(httpx_mock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(CONTENT))

    assert ParadoxScraper(SITE).fetch() == []


class _CountingPacer:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.held: list[tuple[str, float]] = []

    def hold(self, url: str, seconds: float) -> None:
        self.held.append((url, seconds))

    def slow(self, url: str) -> None:
        return None

    async def wait(self, url: str, *, timeout: float | None = None) -> None:
        self.urls.append(url)

    def wait_sync(self, url: str, *, timeout: float | None = None) -> None:
        self.urls.append(url)


def test_a_pacer_spaces_every_request_and_try(httpx_mock) -> None:
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, status_code=429, headers={"Retry-After": "5"})
    httpx_mock.add_response(url=PAGE_A, text=_page())
    pacer = _CountingPacer()

    (job,) = ParadoxScraper(SITE, pacer=pacer).fetch()  # type: ignore[arg-type]

    assert job.title == "Bartender"
    assert pacer.urls == [ROBOTS, INDEX, JOBS_EN, PAGE_A, PAGE_A]
    assert pacer.held == [(PAGE_A, 5.0)]


def _listed() -> Job:
    return Job(
        url=PAGE_A, title="Bartender", company="AMC Theatres", ats_type=ATSType.PARADOX,
        ats_id="careers.amctheatres.com:P1-2025610-7",
    )


def test_get_details_reads_the_posting_page(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_A, text=_page(title="Bartender - Part Time"))
    job = _listed()

    detail = ParadoxScraper(SITE).get_details(job)

    assert (detail.title, detail.description) == ("Bartender - Part Time", "Bring energy to the AMC experience.\nFREE movies")
    assert (detail.location, detail.posted_at) == ("Pompano Beach, FL, US", datetime(2026, 12, 12, 15, 12, 43, 16834, tzinfo=UTC))
    assert job.description is None


@pytest.mark.parametrize("status", [404, 410])
def test_get_details_reports_a_gone_posting_closed(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=PAGE_A, status_code=status)

    with pytest.raises(PostingClosedError):
        ParadoxScraper(SITE).get_details(_listed())


def test_get_details_reports_a_posting_now_applying_elsewhere_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_A, text=_page(apply="https://boards.greenhouse.io/amc/jobs/1"))

    with pytest.raises(PostingClosedError, match=r"applies through boards\.greenhouse\.io"):
        ParadoxScraper(SITE).get_details(_listed())


@pytest.mark.parametrize(
    ("status", "text"), [(403, "<html>403 Forbidden</html>"), (301, ""), (200, "<html>maintenance</html>")],
)
def test_get_details_fails_on_any_other_answer(httpx_mock, status: int, text: str) -> None:
    headers = {"Location": f"{SITE}/jobs"} if status == 301 else {}
    httpx_mock.add_response(url=PAGE_A, status_code=status, text=text, headers=headers)

    with pytest.raises(DetailFetchError):
        ParadoxScraper(SITE).get_details(_listed())


def test_get_details_refuses_an_address_of_another_site() -> None:
    job = _listed().model_copy(update={"url": "https://careers.loblaw.ca/clerk/job/R2000706548"})

    with pytest.raises(DetailFetchError):
        ParadoxScraper(SITE).get_details(job)


def test_robots_txt_keeping_the_job_pages_closed_fails_the_read(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-agent: ats-scrapers\nDisallow: /*/job/\n\nUser-agent: *\nAllow: /\n")
    _site(httpx_mock, PAGE_A)

    with pytest.raises(ScraperError, match=r"robots\.txt keeps"):
        ParadoxScraper(SITE).fetch()


def test_a_robots_txt_answering_a_server_error_closes_the_site(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=503, is_reusable=True)

    with pytest.raises(ScraperError):
        ParadoxScraper(SITE).fetch()

