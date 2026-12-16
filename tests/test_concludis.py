from __future__ import annotations

import csv
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import ConcludisScraper
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.scrapers.concludis import EMBED_QUERY, LIST_PATH, board_tenant

HOST = "acme.concludis.de"
BOARD = f"https://{HOST}{LIST_PATH}"
LIST = f"{BOARD}?{EMBED_QUERY}"
ROBOTS = f"https://{HOST}/robots.txt"
ROBOTS_TEXT = "User-agent: *\nDisallow: /customer/\nDisallow: /prj/intranet/\nDisallow: /bewerber/blatt\n"


def _line(number: int, title: str, path: str | None = None) -> str:
    link = f"https://{HOST}/prj/shw/{path or f'h{number}_0/{number}/Job.htm'}?b=0&lang=de_DE"
    return (
        f"<div onclick=\"cJobboard.openJob('{link}');\" id=\"line_{number}\" class=\"line_0\">"
        f'<span class="headerlink stellenlink">{title}</span></div>'
    )


def _list(lines: list[str], *, summary: str | None = None, last_page: int = 1) -> str:
    paging = (
        f"<a onclick=\"cJobboard.loadPage('{BOARD}?b=0&page={last_page}')\">&gt;|</a>" if last_page > 1 else ""
    )
    head = f'<div class="stellensum">{summary if summary is not None else f"{len(lines)} Stellen gefunden"}</div>'
    return f'<html><body><div class="stellenlst">{head}<div class="stellen list">{"".join(lines)}</div>{paging}</div></body></html>'


def _posting(**fields: object) -> str:
    posting: dict[str, object] = {
        "@context": "http://schema.org",
        "@type": "JobPosting",
        "datePosted": "2026-11-06",
        "title": "Bautechniker*in",
        "description": "<p>Die <strong>HHLA</strong> sucht.</p>",
        "hiringOrganization": {"@type": "Organization", "name": "HHLA Container Technik GmbH"},
        "jobLocation": {
            "@type": "Place",
            "address": {"@type": "PostalAddress", "addressLocality": "Hamburg", "addressCountry": "DE"},
        },
        "employmentType": "FULL_TIME",
    }
    posting.update(fields)
    return f'<html><head><script type="application/ld+json">{json.dumps(posting)}</script></head></html>'


def _robots(httpx_mock, text: str = ROBOTS_TEXT) -> None:
    httpx_mock.add_response(url=ROBOTS, text=text)


def test_registry_resolves_concludis() -> None:
    assert ScraperRegistry.get(ATSType.CONCLUDIS) is ConcludisScraper


def test_reads_the_list_then_each_job_page(httpx_mock) -> None:
    _robots(httpx_mock)
    httpx_mock.add_response(url=LIST, text=_list([_line(7318, "Bautechniker*in")]))
    httpx_mock.add_response(url=f"https://{HOST}/prj/shw/h7318_0/7318/Job.htm?{EMBED_QUERY}", text=_posting())

    job = ConcludisScraper("acme").fetch()[0]

    assert job.title == "Bautechniker*in"
    assert job.company == "HHLA Container Technik GmbH"
    assert job.ats_id == "acme/7318"
    assert str(job.url) == f"https://{HOST}/prj/shw/h7318_0/7318/Job.htm"
    assert job.location is not None and "Hamburg" in job.location
    assert job.country_iso == "DE"
    assert job.posted_at == datetime(2026, 11, 6, tzinfo=UTC)
    assert job.description == "Die HHLA sucht."


def test_the_catalogue_name_is_the_employer(httpx_mock) -> None:
    _robots(httpx_mock)
    httpx_mock.add_response(url=LIST, text=_list([_line(7318, "Bautechniker*in")]))
    httpx_mock.add_response(url=f"https://{HOST}/prj/shw/h7318_0/7318/Job.htm?{EMBED_QUERY}", text=_posting())

    assert ConcludisScraper("acme", company_name="HHLA").fetch()[0].company == "HHLA"


def test_open_applications_are_left_out(httpx_mock) -> None:
    _robots(httpx_mock)
    httpx_mock.add_response(
        url=LIST, text=_list([_line(1, "Initiativbewerbung (m/w/d)"), _line(2, "Legal Counsel")])
    )

    jobs = ConcludisScraper("acme", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["acme/2"]
    assert jobs[0].company == "acme"


def test_reads_every_page(httpx_mock) -> None:
    _robots(httpx_mock)
    first = [_line(n, f"Job {n}") for n in range(1, 4)]
    httpx_mock.add_response(url=LIST, text=_list(first, summary="4 Stellen gefunden", last_page=2))
    httpx_mock.add_response(url=f"{LIST}&page=2", text=_list([_line(4, "Job 4")], summary="4 Stellen gefunden"))

    jobs = ConcludisScraper("acme", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == [f"acme/{n}" for n in range(1, 5)]


def test_reads_a_list_shown_as_a_table(httpx_mock) -> None:
    _robots(httpx_mock)
    rows = "".join(
        f"<tr onclick=\"cJobboard.openJob('https://{HOST}/prj/shw/h{n}_0/{n}/Job.htm?b=0');\" id=\"line_{n}\" class=\"line_0\">"
        f'<td class="line_0 col_1 headerlink td_first">\n{title}</td><td class="line_0 col_2">Puchheim [82178]</td>'
        for n, title in ((15709, "Elektromeister (m/w/d)"), (15700, "Lagerist (m/w/d)"))
    )
    page = (
        '<div class="stellenlst"><div class="stellensum">2 Stellen gefunden</div>'
        f'<div class="stellen list"><table class="stellenlsttable">{rows}</table></div></div>'
    )
    httpx_mock.add_response(url=LIST, text=page)

    jobs = ConcludisScraper("acme", include_descriptions=False).fetch()

    assert [(job.ats_id, job.title) for job in jobs] == [
        ("acme/15709", "Elektromeister (m/w/d)"), ("acme/15700", "Lagerist (m/w/d)"),
    ]


def test_a_list_shorter_than_its_count_fails_closed(httpx_mock) -> None:
    _robots(httpx_mock)
    httpx_mock.add_response(url=LIST, text=_list([_line(1, "Job 1")], summary="3 Stellen gefunden"))

    with pytest.raises(ScraperError, match="counts 3 jobs but lists 1"):
        ConcludisScraper("acme", include_descriptions=False).fetch()


def test_a_list_by_place_names_a_job_once(httpx_mock) -> None:
    _robots(httpx_mock)
    lines = [_line(5, "Verkäufer"), _line(5, "Verkäufer"), _line(6, "Fahrer")]
    httpx_mock.add_response(url=LIST, text=_list(lines, summary="2 Arbeitsorte gefunden"))

    jobs = ConcludisScraper("acme", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["acme/5", "acme/6"]


def test_a_list_without_its_count_fails_closed(httpx_mock) -> None:
    _robots(httpx_mock)
    httpx_mock.add_response(url=LIST, text=_list([_line(1, "Job 1")], summary=""))

    with pytest.raises(ScraperError, match="how many jobs"):
        ConcludisScraper("acme", include_descriptions=False).fetch()


def test_a_board_without_jobs_is_empty(httpx_mock) -> None:
    _robots(httpx_mock)
    httpx_mock.add_response(url=LIST, text=_list([], summary="Derzeit haben wir keine offenen Stellen."))

    assert ConcludisScraper("acme").fetch() == []


def test_a_board_that_sends_its_list_elsewhere_is_not_found(httpx_mock) -> None:
    _robots(httpx_mock)
    httpx_mock.add_response(url=LIST, status_code=302, headers={"Location": "https://karriere.example.com/"})

    with pytest.raises(CompanyNotFoundError):
        ConcludisScraper("acme").fetch()


def test_a_job_page_that_sends_elsewhere_keeps_the_list_fields(httpx_mock) -> None:
    _robots(httpx_mock)
    httpx_mock.add_response(url=LIST, text=_list([_line(9, "Fahrer")]))
    httpx_mock.add_response(
        url=f"https://{HOST}/prj/shw/h9_0/9/Job.htm?{EMBED_QUERY}", status_code=302, headers={"Location": "https://example.com/"}
    )

    job = ConcludisScraper("acme", company_name="Acme").fetch()[0]

    assert (job.title, job.company, job.description) == ("Fahrer", "Acme", None)


def test_a_job_linked_off_the_board_fails_closed(httpx_mock) -> None:
    _robots(httpx_mock)
    line = _line(9, "Fahrer").replace(f"https://{HOST}/", "https://other.concludis.de/")
    httpx_mock.add_response(url=LIST, text=_list([line]))

    with pytest.raises(ScraperError, match="off its board"):
        ConcludisScraper("acme", include_descriptions=False).fetch()


def test_closed_robots_stops_before_the_list(httpx_mock) -> None:
    _robots(httpx_mock, "User-agent: *\nDisallow: /prj/lst/\n")

    with pytest.raises(ScraperError, match=r"robots\.txt"):
        ConcludisScraper("acme").fetch()


def test_job_pages_robots_closes_are_not_opened(httpx_mock) -> None:
    _robots(httpx_mock, "User-agent: *\nDisallow: /prj/shw/\n")
    httpx_mock.add_response(url=LIST, text=_list([_line(9, "Fahrer")]))

    job = ConcludisScraper("acme").fetch()[0]

    assert job.description is None


@pytest.mark.parametrize("value", ["acme", "ACME.concludis.de", f"https://{HOST}/prj/lst/x/GesamtlisteOffenePositionen.htm"])
def test_takes_a_tenant_host_or_address(value: str) -> None:
    assert board_tenant(value) == "acme"


@pytest.mark.parametrize("value", ["", "acme.example.com", "https://www.concludis.de/", "https://a.b.concludis.de/"])
def test_rejects_other_hosts(value: str) -> None:
    with pytest.raises(ScraperError):
        board_tenant(value)


def test_resolves_a_board_address() -> None:
    resolved = resolve_careers_url(f"https://hhla.concludis.de{LIST_PATH}")

    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.CONCLUDIS, "hhla")
    assert resolve_careers_url("https://www.concludis.de/") is None


def test_catalogue_rows_use_the_tenant_and_its_board() -> None:
    with Path("ats-companies/concludis.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    assert [row["name"] for row in rows] == sorted((row["name"] for row in rows), key=str.casefold)
    assert all(row["url"] == f"https://{row['slug']}.concludis.de" for row in rows)
