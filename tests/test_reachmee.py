from __future__ import annotations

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
from ats_scrapers.scrapers import ReachMeeScraper
from ats_scrapers.scrapers.base import ScraperRegistry

VALIDATOR = "8c908dcfa179ca5a04fcfd42e363083d"
BASE = "https://web103.reachmee.com/ext/I018/846"
LIST = f"{BASE}/main?site=6&validator={VALIDATOR}&lang=SE"


def _job_link(job_id: str, title: str, *, base: str = BASE, site: str = "6") -> str:
    return (
        f"<a href='{base}/job?site={site}&lang=SE&validator={VALIDATOR}&job_id={job_id}' "
        f"class='btn btn-link'>{title}</a>"
    )


def _date(label: str, day: str) -> str:
    return (
        f"<span class='show-mobile'>{label}:</span>"
        f'<span data-order="1" style="display:none">{day}</span> {day}'
    )


def _list_page(columns: list[tuple[str, str]], rows: list[list[str]], *, owner: str = "Ludvika kommun") -> str:
    head = "".join(f"<th id='{col}'>{label} <i class='table-sort-column-icon'></i></th>" for col, label in columns)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return (
        f"<html><head><title>{owner} | Lediga jobb</title></head><body class='main_page'>"
        "<div id='mainjoblist'><table class='table table-hover jobsTableClass' id='jobsTable'>"
        f"<caption>Lista på tillgängliga jobb.</caption><thead><tr>{head}</tr></thead>"
        f"<tbody>{body}</tbody><tfoot><tr>{head}</tr></tfoot></table></div></body></html>"
    )


LUDVIKA = _list_page(
    [("col-1", "Tjänst"), ("col-11", "Förvaltning"), ("col-6", "Sista ansökningsdag")],
    [
        [_job_link("7728", "Nämndsekreterare"), "Kommunstyrelsens förvaltning", _date("Sista ansökningsdag", "2026-12-28")],
        [_job_link("7720", "Undersköterskor &amp; vårdbiträden"), "Vård- och omsorgsförvaltningen", _date("Sista ansökningsdag", "2026-12-13")],
    ],
)


def _job_page(
    *, title: str = "Nämndsekreterare", body: str = "<p><strong>Vill du</strong> bidra?</p><h2>Arbetsplatsen</h2><p>Kansliet.</p>",
    job_id: str = "7728",
) -> str:
    return (
        f"<html><head><title>Ludvika kommun | {title}</title></head><body class='job_page'>"
        "<main role='main' class='ad'><div class='jobad-header'>"
        f"<h1 id='jobad-heading' class='heading h1'>{title}</h1></div>"
        "<p class='text-color-muted extid'></p>"
        "<p class='text-color-muted extid'><span>Referensnummer</span> 2026/457</p>"
        f"<div class='jobad-body'><p class='prefix-text'></p>{body}<p class='suffix-text'></p></div>"
        f"<nav class='footer-navigation'><a href='{BASE}/apply?site=6&lang=SE&validator={VALIDATOR}&job_id={job_id}' class='button'>Ansök</a></nav>"
        "</main></body></html>"
    )


CLOSED_PAGE = (
    "<html><head><title>Ludvika kommun</title></head><body><main>"
    "<p>Jobbannonsen är inte längre tillgänglig</p><a href='#'>Tillbaka</a></main></body></html>"
)


def test_registry_and_addresses_resolve_reachmee() -> None:
    assert ScraperRegistry.get(ATSType.REACHMEE) is ReachMeeScraper
    for address in (
        LIST,
        f"{BASE}/job?site=6&lang=SE&validator={VALIDATOR}&job_id=7728",
        f"{BASE}/main?site=6&validator={VALIDATOR.upper()}&lang=se&rmpage=job&rmjob=7728",
        f"{BASE}/apply?site=6&lang=SE&validator={VALIDATOR}&job_id=7728",
    ):
        resolved = resolve_careers_url(address)
        assert resolved is not None, address
        assert (resolved.ats, resolved.slug) == (ATSType.REACHMEE, LIST)
    for address in (
        f"{BASE}/main?site=6&lang=SE",
        "https://site201.reachmee.com/ltu/lonespann",
        "https://harnosand.attract.reachmee.com/jobs",
        f"https://web103.reachmee.com/other/I018/846/main?site=6&validator={VALIDATOR}",
    ):
        assert resolve_careers_url(address) is None, address


@pytest.mark.parametrize(
    "address",
    [
        f"https://evil.example/ext/I018/846/main?site=6&validator={VALIDATOR}&lang=SE",
        f"http://web103.reachmee.com/ext/I018/846/main?site=6&validator={VALIDATOR}&lang=SE",
        f"{BASE}/main?site=6&lang=SE",
        f"{BASE}/main?site=x&validator={VALIDATOR}&lang=SE",
        f"{BASE}/main?site=6&validator={VALIDATOR}&lang=Swedish",
        "acme",
    ],
)
def test_rejects_an_address_that_is_not_a_job_list(address: str) -> None:
    with pytest.raises(ScraperError):
        ReachMeeScraper(address)


def test_names_a_board_by_its_list_whatever_address_is_given() -> None:
    scraper = ReachMeeScraper(f"{BASE}/job?site=6&lang=se&validator={VALIDATOR}&job_id=7728")

    assert scraper.company_slug == LIST


def test_reads_a_list(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)

    first, second = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert first.global_id == "reachmee:I018/846/7728"
    assert str(first.url) == f"{BASE}/job?site=6&lang=SE&validator={VALIDATOR}&job_id=7728"
    assert first.apply_url == first.url
    assert (first.title, first.company) == ("Nämndsekreterare", "Ludvika kommun")
    assert first.department == "Kommunstyrelsens förvaltning"
    assert first.application_deadline == datetime(2026, 12, 28, tzinfo=UTC)
    assert (first.posted_at, first.location, first.country_iso) == (None, None, None)
    assert first.language == "sv"
    assert first.description is None
    assert second.title == "Undersköterskor & vårdbiträden"
    assert len(httpx_mock.get_requests()) == 1


def test_a_site_named_before_an_empty_title_part(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA.replace("Ludvika kommun | Lediga jobb", "Socialstyrelsen |"))

    jobs = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert {job.company for job in jobs} == {"Socialstyrelsen"}


def test_the_catalog_name_wins_over_the_page_title(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)

    jobs = ReachMeeScraper(LIST, company_name=" Ludvika  kommun AB ", include_descriptions=False).fetch()

    assert {job.company for job in jobs} == {"Ludvika kommun AB"}


def test_reads_every_column_by_its_field_id(httpx_mock) -> None:
    page = _list_page(
        [
            ("col-2", "Uppdragsid"), ("col-1", "Job rubrik"), ("col-5", "Publicerad"),
            ("col-6", "Sista ansökningsdag"), ("col-7", "Geografiskt område nivå 1"),
            ("col-8", "Geografiskt område nivå 2"), ("col-9", "Geografiskt område nivå 3"),
            ("col-14", "Kompetensområde nivå 1"), ("col-17", "Anställningsform"),
        ],
        [[
            "11699", _job_link("11979", "Serviceledare"), _date("Publicerad", "2026-12-04"),
            _date("Sista ansökningsdag", "2026-12-27"), "Sverige", "Skåne län", "Helsingborg",
            "Ventilation", "Tillsvidareanställning, heltid",
        ]],
        owner="Bravida Sverige AB",
    )
    httpx_mock.add_response(url=LIST, text=page)

    (job,) = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert job.company == "Bravida Sverige AB"
    assert job.requisition_id == "11699"
    assert job.posted_at == datetime(2026, 12, 4, tzinfo=UTC)
    assert job.application_deadline == datetime(2026, 12, 27, tzinfo=UTC)
    assert (job.location, job.region, job.country_iso) == ("Helsingborg", None, "SE")
    assert job.locations == [JobLocation(label="Helsingborg", city="Helsingborg", region="Skåne län", country_iso="SE")]
    assert job.job_category == "Ventilation"
    assert job.commitment == "Tillsvidareanställning, heltid"
    assert (job.employment_type, job.engagement_type) == ("FULL_TIME", "permanent")


def test_a_county_without_a_place_is_the_location(httpx_mock) -> None:
    page = _list_page(
        [("col-1", "Tjänst"), ("col-7", "Land"), ("col-8", "Län")],
        [[_job_link("1", "Sjuksköterska"), "Sverige", "Skåne län"], [_job_link("2", "Lärare"), "Sverige", ""]],
    )
    httpx_mock.add_response(url=LIST, text=page)

    first, second = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert (first.location, first.country_iso) == ("Skåne län, SE", "SE")
    assert first.locations == [JobLocation(label="Skåne län, SE", city=None, region="Skåne län", country_iso="SE")]
    assert (second.location, second.region) == ("SE", None)


def test_a_work_mode_as_the_place_stays_the_location(httpx_mock) -> None:
    page = _list_page([("col-1", "Tjänst"), ("col-9", "Ort")], [[_job_link("1", "Utvecklare"), "Remote"]])
    httpx_mock.add_response(url=LIST, text=page)

    (job,) = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert (job.location, job.locations) == ("Remote", None)


def test_a_work_mode_beside_a_county_or_country_stays_the_location(httpx_mock) -> None:
    page = _list_page(
        [("col-1", "Tjänst"), ("col-7", "Land"), ("col-8", "Län"), ("col-9", "Ort")],
        [
            [_job_link("1", "Utvecklare"), "Sverige", "Skåne län", "Hybrid"],
            [_job_link("2", "Testare"), "Sverige", "", "Remote"],
        ],
    )
    httpx_mock.add_response(url=LIST, text=page)

    first, second = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert first.location == "Hybrid"
    assert first.locations == [JobLocation(label="Skåne län, SE", city=None, region="Skåne län", country_iso="SE")]
    assert (second.location, second.country_iso) == ("Remote", "SE")


@pytest.mark.parametrize(
    ("label", "employment", "engagement"),
    [
        ("Visstidsanställning, deltid", "PART_TIME", "fixed_term"),
        ("Vikariat", None, "fixed_term"),
        ("Heltid", "FULL_TIME", None),
        ("Heltid eller deltid", None, None),
        ("Timanställning", None, None),
    ],
)
def test_reads_the_kind_of_employment(
    httpx_mock, label: str, employment: str | None, engagement: str | None,
) -> None:
    page = _list_page(
        [("col-1", "Tjänst"), ("col-17", "Anställningsform")], [[_job_link("1", "Lärare"), label]],
    )
    httpx_mock.add_response(url=LIST, text=page)

    (job,) = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert (job.employment_type, job.engagement_type) == (employment, engagement)


def test_reads_a_column_by_its_id_whatever_its_heading_says(httpx_mock) -> None:
    page = _list_page(
        [("col-9", "Förvaltning"), ("col-1", "Ort"), ("col-11", "Sista ansökningsdag")],
        [["Ludvika", _job_link("1", "Lärare"), "Barn- och utbildningsförvaltningen"]],
    )
    httpx_mock.add_response(url=LIST, text=page)

    (job,) = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert (job.title, job.location, job.department) == ("Lärare", "Ludvika", "Barn- och utbildningsförvaltningen")
    assert job.application_deadline is None


def test_department_and_unit_columns(httpx_mock) -> None:
    page = _list_page(
        [("col-1", "Tjänst"), ("col-11", "Bolag"), ("col-12", "Avdelning")],
        [[_job_link("1", "Elnätsingenjör"), "Skellefteå Kraft Elnät AB", "Nätplanering"]],
    )
    httpx_mock.add_response(url=LIST, text=page)

    (job,) = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert (job.department, job.team) == ("Skellefteå Kraft Elnät AB", "Nätplanering")


def test_keeps_a_job_once_and_skips_links_to_other_sites(httpx_mock) -> None:
    page = _list_page(
        [("col-1", "Tjänst")],
        [
            [_job_link("1", "Lärare")],
            [_job_link("1", "Lärare")],
            [_job_link("2", "Kock", site="7")],
            [_job_link("5", "Vaktmästare").replace(VALIDATOR, "0" * 32)],
            [_job_link("3", "Städare", base="https://web103.reachmee.com/ext/I018/999")],
            [_job_link("4", "  ")],
        ],
    )
    httpx_mock.add_response(url=LIST, text=page)

    jobs = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["I018/846/1"]


OLDER_LIST = (
    "<html><head><title>Försvarsmakten | Lediga jobb</title></head><body>"
    "<table class='jobsTableClass' id='jobsTable'><thead>"
    '<th id="col-4">Befattning</th><th id="col-14">Yrkesområde</th><th id="col-9">Arbetsort</th>'
    '<th id="col-7">Land</th><th id="col-6">Sista ansökningsdatum</th></thead><tbody>'
    f"""<tr class="jobs" id="51302" onclick="document.location='{BASE}/job?site=6&lang=SE&validator={VALIDATOR}&job_id=51302'">"""
    '<td headers="col-4" class="comHeader">Kompanichef vid 215.Flygunderhållskompaniet</td>'
    '<td headers="col-14" class="carea">Officer, Specialistofficer</td>'
    '<td headers="col-9" class="jobtown">Linköping</td>'
    '<td headers="col-7" class="jobcountry">Sverige</td>'
    '<td headers="col-6" class="publishto"><span data-order="1" style="display:none">2027-01-29</span> 2027-01-29</td>'
    "</tr></tbody></table></body></html>"
)
OLDER_JOB = (
    "<html><head><title>Försvarsmakten | Kompanichef</title></head><body class='jobPage'>"
    "<div class='welcome'><h1>Kompanichef vid 215.Flygunderhållskompaniet <span>Linköping</span></h1>"
    f"<p><a class='button' href='{BASE}/apply?site=6&lang=SE&validator={VALIDATOR}&job_id=51302'>Ansök</a></p></div>"
    "<div class='jobDescription' role='main'><p class='prefixtext'></p><p>Är du intresserad?</p>"
    "<p><strong>Kvalifikationer</strong><br />• Godkänd officersutbildning</p></div></body></html>"
)


def test_reads_a_site_on_the_older_template(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=OLDER_LIST)
    httpx_mock.add_response(url=f"{BASE}/job?site=6&lang=SE&validator={VALIDATOR}&job_id=51302", text=OLDER_JOB)
    scraper = ReachMeeScraper(LIST)

    (job,) = scraper.fetch()

    assert job.ats_id == "I018/846/51302"
    assert (job.title, job.company) == ("Kompanichef vid 215.Flygunderhållskompaniet", "Försvarsmakten")
    assert str(job.apply_url) == f"{BASE}/apply?site=6&lang=SE&validator={VALIDATOR}&job_id=51302"
    assert (job.location, job.country_iso, job.job_category) == ("Linköping", "SE", "Officer, Specialistofficer")
    assert job.application_deadline == datetime(2027, 1, 29, tzinfo=UTC)
    assert job.description == "Är du intresserad?\nKvalifikationer\n• Godkänd officersutbildning"
    httpx_mock.add_response(url=str(job.url), text=OLDER_JOB)
    assert scraper.get_details(job).description == job.description


@pytest.mark.parametrize(
    "title",
    [
        "Spontanansökan", "Spontan ansökan till Individ- och familjeomsorgen", "Öppen ansökan Kronoberg",
        "Tekniker lås- och säkerhetssystem - öppen ansökan", "Intresseanmälan timvikariat förskola",
        "Generell intresseanmälan", "Fritidsledare (intresseanmälan)", "Open application",
        "Åpen søknad SalMar Farming AS",
        "General application - Stockholm", "Open application / Stockholm", "Open application — Göteborg",
        "Open application, Malmö",
    ],
)
def test_leaves_out_open_applications(httpx_mock, title: str) -> None:
    page = _list_page([("col-1", "Tjänst")], [[_job_link("1", title)], [_job_link("2", "Lärare")]])
    httpx_mock.add_response(url=LIST, text=page)

    jobs = ReachMeeScraper(LIST, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["I018/846/2"]


@pytest.mark.parametrize(
    "title", ["Försvarsmeteorolog - Intresseanmälan för testerna", "Open Application Security Engineer"],
)
def test_a_job_named_like_an_open_application_is_a_job(httpx_mock, title: str) -> None:
    page = _list_page([("col-1", "Tjänst")], [[_job_link("1", title)]])
    httpx_mock.add_response(url=LIST, text=page)

    assert len(ReachMeeScraper(LIST, include_descriptions=False).fetch()) == 1


def test_a_site_with_only_an_open_application_has_no_jobs(httpx_mock) -> None:
    page = _list_page([("col-1", "Tjänst")], [[_job_link("1", "Spontanansökan")]])
    httpx_mock.add_response(url=LIST, text=page)

    assert ReachMeeScraper(LIST).fetch() == []


@pytest.mark.parametrize("rows", [[], [["Det finns inga lediga tjänster att söka"]]])
def test_an_empty_list_is_an_empty_board(httpx_mock, rows: list[list[str]]) -> None:
    httpx_mock.add_response(url=LIST, text=_list_page([("col-1", "Tjänst"), ("col-6", "Sista ansökningsdag")], rows))

    assert ReachMeeScraper(LIST).fetch() == []


def test_a_list_with_only_the_no_jobs_notice_is_an_empty_board(httpx_mock) -> None:
    page = (
        "<html><head><title>Formas</title></head><body><div class='container jobListContainer'>"
        "<div role='main' class='joblist'><p class='jobs-none'>Det finns inga lediga tjänster att söka</p></div>"
        "</div></body></html>"
    )
    httpx_mock.add_response(url=LIST, text=page)

    assert ReachMeeScraper(LIST).fetch() == []


@pytest.mark.parametrize(("held", "empty"), [
    ("<p class='text-muted text-center'>Det finns inga lediga tjänster att söka</p>", True),
    ("<p class='text-muted text-center'>Ett fel har inträffat</p>", False),
    ("<p>Det finns inga lediga tjänster att söka</p><div>Kock</div>", False),
    ("", False),
])
def test_a_job_list_that_holds_only_the_words_for_an_empty_table(httpx_mock, held: str, empty: bool) -> None:
    script = '<script>$(".jobsTableClass").dataTable({"oLanguage":{"sZeroRecords":"Det finns inga lediga tj\\u00e4nster att s\\u00f6ka","sSearch":"S"}})</script>'
    httpx_mock.add_response(url=LIST, text=f"<html><body>{script}<div id='mainjoblist'>{held}</div></body></html>")

    if empty:
        assert ReachMeeScraper(LIST).fetch() == []
    else:
        with pytest.raises(ScraperError, match="unrecognized job list"):
            ReachMeeScraper(LIST).fetch()


def test_words_for_an_empty_table_that_are_not_json_leave_the_other_notice(httpx_mock) -> None:
    script = '<script>x({"sZeroRecords":"Ingen\\x27 tj"})</script>'
    httpx_mock.add_response(
        url=LIST, text=f"<html><body>{script}<div id='mainjoblist'><p class='jobs-none'>Inga</p></div></body></html>",
    )

    assert ReachMeeScraper(LIST).fetch() == []


def test_a_list_whose_jobs_cannot_be_read_fails(httpx_mock) -> None:
    page = _list_page([("col-1", "Tjänst")], [[_job_link("1", " ")]])
    httpx_mock.add_response(url=LIST, text=page)

    with pytest.raises(ScraperError, match="none could be read"):
        ReachMeeScraper(LIST).fetch()


def test_an_unknown_site_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, status_code=404, text="<title>404 Page Not Found</title>")

    with pytest.raises(CompanyNotFoundError):
        ReachMeeScraper(LIST).fetch()


@pytest.mark.parametrize(
    ("status", "headers", "body", "message"),
    [
        (302, {"location": "https://www.reachmee.com/"}, "", "moved"),
        (200, {}, "<html><body>Underhåll</body></html>", "unrecognized job list"),
    ],
)
def test_a_page_that_is_not_a_job_list_fails(
    httpx_mock, status: int, headers: dict[str, str], body: str, message: str,
) -> None:
    httpx_mock.add_response(url=LIST, status_code=status, headers=headers, text=body)

    with pytest.raises(ScraperError, match=message):
        ReachMeeScraper(LIST).fetch()


def test_reads_the_description_from_the_job_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    httpx_mock.add_response(url=f"{BASE}/job?site=6&lang=SE&validator={VALIDATOR}&job_id=7728", text=_job_page())
    httpx_mock.add_response(url=f"{BASE}/job?site=6&lang=SE&validator={VALIDATOR}&job_id=7720", text=CLOSED_PAGE)

    first, second = ReachMeeScraper(LIST).fetch()

    assert first.description == "Vill du bidra?\nArbetsplatsen\nKansliet."
    assert first.requisition_id == "2026/457"
    assert str(first.apply_url) == f"{BASE}/apply?site=6&lang=SE&validator={VALIDATOR}&job_id=7728"
    assert (second.description, second.requisition_id) == (None, None)
    assert second.apply_url == second.url


def test_reads_a_page_whose_heading_is_an_h2_and_prints_the_place_unlabelled(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    scraper = ReachMeeScraper(LIST, include_descriptions=False)
    job = scraper.fetch()[0]
    page = _job_page().replace(
        "<h1 id='jobad-heading' class='heading h1'>Nämndsekreterare</h1>",
        "<h2 id='jobad-heading' class='heading h1'>Nämndsekreterare</h2>",
    ).replace("<p class='text-color-muted extid'></p>", "<p class='text-color-muted extid'>Sundbyberg</p>")
    httpx_mock.add_response(url=str(job.url), text=page)

    detail = scraper.get_details(job)

    assert (detail.title, detail.requisition_id) == ("Nämndsekreterare", "2026/457")


def test_the_job_page_heading_wins_over_a_shortened_list_title(httpx_mock) -> None:
    page = _list_page([("col-1", "Tjänst")], [[_job_link("7728", "C Armésektionen")]])
    httpx_mock.add_response(url=LIST, text=page)
    httpx_mock.add_response(
        url=f"{BASE}/job?site=6&lang=SE&validator={VALIDATOR}&job_id=7728",
        text=_job_page(title="Chef Armésektionen"),
    )

    (job,) = ReachMeeScraper(LIST).fetch()

    assert job.title == "Chef Armésektionen"


def test_a_job_without_online_applications_is_applied_for_from_its_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    scraper = ReachMeeScraper(LIST, include_descriptions=False)
    job = scraper.fetch()[0]
    without_form = _job_page().replace(
        f"<nav class='footer-navigation'><a href='{BASE}/apply?site=6&lang=SE&validator={VALIDATOR}&job_id=7728' class='button'>Ansök</a></nav>",
        "",
    )
    httpx_mock.add_response(url=str(job.url), text=without_form)

    assert scraper.get_details(job).apply_url == job.url


@pytest.mark.parametrize("status", [403, 429, 503])
def test_a_job_page_refused_or_down_leaves_the_job_as_listed(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    httpx_mock.add_response(
        url=f"{BASE}/job?site=6&lang=SE&validator={VALIDATOR}&job_id=7728", status_code=status, is_reusable=True,
    )
    httpx_mock.add_response(
        url=f"{BASE}/job?site=6&lang=SE&validator={VALIDATOR}&job_id=7720",
        text=_job_page(title="Undersköterskor", job_id="7720"),
    )

    first, second = ReachMeeScraper(LIST).fetch()

    assert (first.title, first.description) == ("Nämndsekreterare", None)
    assert second.description == "Vill du bidra?\nArbetsplatsen\nKansliet."
    assert str(second.apply_url) == f"{BASE}/apply?site=6&lang=SE&validator={VALIDATOR}&job_id=7720"


def test_an_apply_link_to_another_job_is_not_the_jobs_own(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    scraper = ReachMeeScraper(LIST, include_descriptions=False)
    job = scraper.fetch()[0]
    httpx_mock.add_response(url=str(job.url), text=_job_page(job_id="7720"))

    assert scraper.get_details(job).apply_url == job.url


def test_get_description_is_none_when_the_page_cannot_be_read(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    scraper = ReachMeeScraper(LIST, include_descriptions=False)
    job = scraper.fetch()[0]
    httpx_mock.add_response(url=str(job.url), status_code=503, is_reusable=True)

    assert scraper.get_description(job) is None


def test_get_description_fills_the_job_from_its_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    scraper = ReachMeeScraper(LIST, include_descriptions=False)
    job = scraper.fetch()[0]
    httpx_mock.add_response(url=str(job.url), text=_job_page())

    assert scraper.get_description(job) == "Vill du bidra?\nArbetsplatsen\nKansliet."
    assert job.requisition_id == "2026/457"


def test_get_details_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    scraper = ReachMeeScraper(LIST, include_descriptions=False)
    job = scraper.fetch()[0]
    httpx_mock.add_response(url=str(job.url), text=_job_page())

    detail = scraper.get_details(job)

    assert detail is not job
    assert job.description is None
    assert detail.description == "Vill du bidra?\nArbetsplatsen\nKansliet."
    assert detail.department == "Kommunstyrelsens förvaltning"


def test_get_details_reports_a_closed_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    scraper = ReachMeeScraper(LIST, include_descriptions=False)
    job = scraper.fetch()[0]
    httpx_mock.add_response(url=str(job.url), text=CLOSED_PAGE)

    with pytest.raises(PostingClosedError):
        scraper.get_details(job)


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [(404, "Not Found", 404), (429, "Too Many Requests", 429), (200, "<html>Underhåll</html>", 200)],
)
def test_get_details_reports_an_answer_that_is_not_the_posting(
    httpx_mock, status: int, body: str, expected: int,
) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    scraper = ReachMeeScraper(LIST, include_descriptions=False)
    job = scraper.fetch()[0]
    httpx_mock.add_response(url=str(job.url), status_code=status, text=body)

    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(job)

    assert raised.value.status_code == expected


def test_get_details_reads_no_page_of_another_site(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=LUDVIKA)
    scraper = ReachMeeScraper(LIST, include_descriptions=False)
    job = scraper.fetch()[0]
    other = job.model_copy(update={"url": f"{BASE}/job?site=7&lang=SE&validator={VALIDATOR}&job_id=7728"})

    with pytest.raises(DetailFetchError):
        scraper.get_details(other)

    assert len(httpx_mock.get_requests()) == 1
