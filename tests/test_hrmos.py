from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, DetailFetchError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import HrmosScraper
from ats_scrapers.scrapers.base import ScraperRegistry

TENANT = "acme"
LISTING_URL = f"https://hrmos.co/pages/{TENANT}/jobs"


def _card(
    job_id: str,
    *,
    title: str = "Backend Engineer",
    company: str | None = None,
    location: str = "東京都渋谷区",
    commitment: str = "正社員",
    description: str = "Build reliable distributed systems.",
) -> str:
    company_tag = f"<li>{company}</li>" if company else ""
    return f"""
      <li class="pg-list-cassette">
        <a href="https://hrmos.co/pages/{TENANT}/jobs/{job_id}">
          <div class="pg-list-cassette-detail">
            <h2>{title}</h2>
            <span class="pg-list-cassette-body">{description}</span>
          </div>
          <ul class="sg-tags">
            {company_tag}
            <li>Engineering</li>
            <li>{commitment}</li>
            <li class="sg-tag-location">{location}</li>
          </ul>
        </a>
      </li>
    """


def _page(
    cards: list[str],
    *,
    total: int | None = None,
    displayed: int | None = None,
    company: str = "Acme Group すべての求人一覧",
) -> str:
    total = len(cards) if total is None else total
    displayed = len(cards) if displayed is None else displayed
    return f"""
      <html><body>
        <h1 class="sg-corporate-name">{company}</h1>
        <div class="pg-list-wrapper">
          <div>
            <h3 class="jobCategory-title">会社名</h3>
            <div class="sg-filter-button">Acme Japan</div>
          </div>
          <ul>{''.join(cards)}</ul>
          <p class="pg-count">全 {total:,} 件中 {displayed:,} 件 を表示しています</p>
        </div>
      </body></html>
    """


def test_registry_resolves_hrmos() -> None:
    assert ScraperRegistry.get(ATSType.HRMOS) is HrmosScraper


def test_fetches_server_rendered_jobs_with_structured_fields(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_page(
            [
                _card(
                    "B0000012",
                    title="フルリモート Backend Engineer",
                    company="Acme Japan",
                )
            ]
        ),
    )

    job = HrmosScraper(TENANT).fetch()[0]

    assert job.ats_type is ATSType.HRMOS
    assert job.ats_id == "acme:B0000012"
    assert job.title == "フルリモート Backend Engineer"
    assert job.company == "Acme Japan"
    assert str(job.url) == "https://hrmos.co/pages/acme/jobs/B0000012"
    assert str(job.apply_url) == "https://hrmos.co/pages/acme/jobs/B0000012/apply"
    assert job.location == "東京都渋谷区"
    assert job.country_iso == "JP"
    assert job.region == "Asia"
    assert job.is_remote is True
    assert job.employment_type == "FULL_TIME"
    assert job.commitment == "正社員"
    assert job.description == "Build reliable distributed systems."
    assert job.language == "ja"
    assert job.raw == {"tags": ["Engineering"]}


def test_listing_only_mode_omits_description(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_page([_card("1")]))

    job = HrmosScraper(TENANT, include_descriptions=False).fetch()[0]

    assert job.description is None
    assert job.ats_id == "acme:1"


def test_default_company_strips_hrmos_heading_suffix(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_page([_card("1")]))

    job = HrmosScraper(TENANT).fetch()[0]

    assert job.company == "Acme Group"


def test_paginates_until_advertised_total(httpx_mock) -> None:
    first_cards = [_card(str(index)) for index in range(100)]
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_page(first_cards, total=101),
    )
    httpx_mock.add_response(
        url=f"{LISTING_URL}?page=2",
        text=_page([_card("100")], total=101),
    )

    jobs = HrmosScraper(TENANT, include_descriptions=False).fetch()

    assert len(jobs) == 101
    assert jobs[-1].ats_id == "acme:100"


def test_total_mismatch_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_page([_card("1")], total=2),
    )

    with pytest.raises(ScraperError, match="expected 2 jobs"):
        HrmosScraper(TENANT).fetch()


def test_page_metadata_change_fails_closed(httpx_mock) -> None:
    first_cards = [_card(str(index)) for index in range(100)]
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_page(first_cards, total=101),
    )
    httpx_mock.add_response(
        url=f"{LISTING_URL}?page=2",
        text=_page([_card("100")], total=102),
    )

    with pytest.raises(ScraperError, match="changed while paginating"):
        HrmosScraper(TENANT).fetch()


def test_duplicate_job_ids_fail_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_page([_card("1"), _card("1")]),
    )

    with pytest.raises(ScraperError, match="duplicate job IDs"):
        HrmosScraper(TENANT).fetch()


def test_advertised_page_count_mismatch_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_page([_card("1")], displayed=2),
    )

    with pytest.raises(ScraperError, match="advertised 2 jobs"):
        HrmosScraper(TENANT).fetch()


def test_unrecognized_html_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text="<html><body>maintenance</body></html>",
    )

    with pytest.raises(ScraperError, match="unrecognized careers page"):
        HrmosScraper(TENANT).fetch()


def test_board_without_published_jobs_returns_empty(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text="""
          <html><body>
            <h1 class="sg-corporate-name">株式会社アクメ 求人一覧</h1>
            <div class="pg-list-wrapper">
              <section class="sg-wrapper sg-unavailable-notifier">
                <h2>公開されている 株式会社アクメ の求人はありません。</h2>
                <p><a href="./">株式会社アクメ 採用情報へ</a></p>
              </section>
            </div>
          </body></html>
        """,
    )

    assert HrmosScraper(TENANT).fetch() == []


def test_unavailable_notice_without_no_jobs_text_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text="""
          <html><body>
            <h1 class="sg-corporate-name">株式会社アクメ 求人一覧</h1>
            <section class="sg-unavailable-notifier"><h2>メンテナンス中</h2></section>
          </body></html>
        """,
    )

    with pytest.raises(ScraperError, match="unrecognized careers page"):
        HrmosScraper(TENANT).fetch()


def test_untrusted_job_url_fails_closed(httpx_mock) -> None:
    bad = _card("1").replace(
        "https://hrmos.co/pages/acme/jobs/1",
        "https://evil.example/pages/acme/jobs/1",
    )
    httpx_mock.add_response(url=LISTING_URL, text=_page([bad]))

    with pytest.raises(ScraperError, match="untrusted job URL"):
        HrmosScraper(TENANT).fetch()


def test_404_maps_to_company_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, status_code=404)

    with pytest.raises(CompanyNotFoundError):
        HrmosScraper(TENANT).fetch()


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "bad_slug",
        "../acme",
        "https://hrmos.co/pages/acme/jobs",
        "acme.example",
    ],
)
def test_rejects_untrusted_tenant_identifiers(slug: str) -> None:
    with pytest.raises(ScraperError, match="HrmosScraper"):
        HrmosScraper(slug)


JOB_URL = f"{LISTING_URL}/0000006"


def _job() -> Job:
    return Job(
        url=JOB_URL, title="監査", company="Acme", ats_type=ATSType.HRMOS, ats_id=f"{TENANT}:0000006",
        location="東京都",
    )


def _job_page(posted: str = "2026-12-07T03:07:09.000Z") -> str:
    return (
        '<html><head><script type="application/ld+json">{"@context":"http://schema.org/",'
        f'"@type":"JobPosting","datePosted":"{posted}",'
        '"description":"\\u003Cp\\u003E■業務内容\\u003Cbr/\\u003EM\\u0026amp;A\\u003C/p\\u003E",'
        '"title":"監査","validThrough":"2031-12-25T15:21:18.355Z"}</script></head><body></body></html>'
    )


def test_get_details_reads_the_job_page(httpx_mock) -> None:
    httpx_mock.add_response(url=JOB_URL, text=_job_page())
    job = _job()

    read = HrmosScraper(TENANT).get_details(job)

    assert read.posted_at == datetime(2026, 12, 7, 3, 7, 9, tzinfo=UTC)
    assert read.description == "■業務内容\nM&A"
    assert read.location == "東京都"
    assert job.posted_at is None


def test_get_description_dates_a_job_listed_without_a_text(httpx_mock) -> None:
    httpx_mock.add_response(url=JOB_URL, text=_job_page())
    job = _job()

    assert HrmosScraper(TENANT).get_description(job) == "■業務内容\nM&A"
    assert job.posted_at == datetime(2026, 12, 7, 3, 7, 9, tzinfo=UTC)


def test_get_description_keeps_the_text_of_the_listing(httpx_mock) -> None:
    job = _job().model_copy(update={"description": "Listed"})

    assert HrmosScraper(TENANT).get_description(job) == "Listed"
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("posted", ["soon", "2026-12-07", "0001-01-01T00:00:00+09:00"])
def test_a_job_page_without_a_readable_date_gives_none(httpx_mock, posted) -> None:
    httpx_mock.add_response(url=JOB_URL, text=_job_page(posted))

    assert HrmosScraper(TENANT).get_details(_job()).posted_at is None


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        ({"status_code": 404}, 404),
        ({"text": "<html></html>"}, 200),
        ({"content": b"<html>", "headers": {"Content-Type": "text/html; charset=utf-16"}}, 200),
        ({"content": b"<html>", "headers": {"Content-Type": "text/html; charset=rot13"}}, 200),
        ({"text": '<script type="application/ld+json">{"@type":"JobPosting"}</script>'}, 200),
    ],
)
def test_a_page_that_is_not_the_job_is_a_failure(httpx_mock, answer, status) -> None:
    httpx_mock.add_response(url=JOB_URL, is_reusable=True, **answer)

    with pytest.raises(DetailFetchError) as caught:
        HrmosScraper(TENANT).get_details(_job())

    assert caught.value.status_code == status
    assert HrmosScraper(TENANT).get_description(_job()) is None


def test_a_request_that_cannot_be_made_is_a_failure() -> None:
    scraper = HrmosScraper(TENANT, proxy="http://proxy.test:bad")

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code is None


@pytest.mark.parametrize("error", [TimeoutError("no turn in time"), OSError("no route"), ImportError("no socksio")])
def test_a_transport_that_fails_outside_httpx_is_a_failure(error) -> None:
    def send(request: httpx.Request) -> httpx.Response:
        raise error

    scraper = HrmosScraper(TENANT)
    scraper.transport = httpx.MockTransport(send)

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code is None
    assert scraper.get_description(_job()) is None


def test_a_posting_in_a_graph_is_read(httpx_mock) -> None:
    page = _job_page().replace('{"@context"', '{"@graph":[{"@type":"WebSite"},{"@context"').replace("}</script>", "}]}</script>")
    httpx_mock.add_response(url=JOB_URL, text=page)

    assert HrmosScraper(TENANT).get_details(_job()).posted_at == datetime(2026, 12, 7, 3, 7, 9, tzinfo=UTC)


def test_a_link_to_another_posting_is_not_requested(httpx_mock) -> None:
    for fields in ({"ats_id": f"{TENANT}:7"}, {"url": "https://hrmos.co/pages/other/jobs/0000006"}):
        job = Job.model_validate({**_job().model_dump(), **fields})
        with pytest.raises(DetailFetchError):
            HrmosScraper(TENANT).get_details(job)

    assert httpx_mock.get_requests() == []
