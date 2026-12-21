"""join.com: slug -> company id, then the GraphQL publicJobs listing."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, NotModifiedError, ScraperError
from ats_scrapers.scrapers import JoinComScraper

GRAPHQL = "https://join.com/candidate-api/graphql"


def _company_page(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://join.com/companies/acme",
        text=(
            '<html><script>{"company":{"id":42,"name":"Acme GmbH",'
            '"domain":"acme"}}</script></html>'
        ),
    )


def _listing(items: list, *, page_count: int = 1, row_count: int | None = None) -> dict:
    return {
        "data": {
            "publicJobs": {
                "items": items,
                "pageInfo": {
                    "pageCount": page_count,
                    "rowCount": len(items) if row_count is None else row_count,
                },
            }
        }
    }


def _item(job_id: int, title: str = "Designer") -> dict:
    return {
        "id": job_id,
        "idParam": f"{job_id}-designer",
        "title": title,
        "createdAt": "2026-10-01T09:00:00.000Z",
        "workplaceType": "HYBRID",
        "remoteType": None,
        "city": {"cityName": "Berlin", "countryName": "Germany"},
        "category": {"name": "Design"},
        "employmentType": {"name": "Employee"},
    }


def _scraper() -> JoinComScraper:
    return JoinComScraper("acme", include_descriptions=False)


def _graphql_inputs(httpx_mock) -> list[dict]:
    return [
        json.loads(r.content)["variables"]["input"]
        for r in httpx_mock.get_requests(method="POST", url=GRAPHQL)
    ]


def test_join_com_lists_jobs_via_graphql(httpx_mock) -> None:
    _company_page(httpx_mock)
    httpx_mock.add_response(
        method="POST", url=GRAPHQL, json=_listing([_item(100), None], row_count=1)
    )

    jobs = _scraper().fetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Designer"
    assert job.ats_id == "100"
    assert str(job.url) == "https://join.com/companies/acme/jobs/100-designer"
    assert job.location == "Berlin, Germany"
    assert job.commitment == "Employee"
    assert job.posted_at == datetime(2026, 10, 1, 9, tzinfo=UTC)
    assert job.source_created_at == datetime(2026, 10, 1, 9, tzinfo=UTC)
    assert job.source_updated_at is None
    assert job.raw == {
        "category": {"name": "Design"},
        "employmentType": {"name": "Employee"},
        "workplaceType": "HYBRID",
    }
    [request] = httpx_mock.get_requests(method="POST", url=GRAPHQL)
    assert request.headers["content-language"] == "en-us"
    assert _graphql_inputs(httpx_mock) == [
        {
            "companyId": 42,
            "paginationPage": {"page": 1, "pageSize": 100},
            "sort": [
                {"name": "title", "direction": "ASC"},
                {"name": "id", "direction": "ASC"},
            ],
        }
    ]


@pytest.mark.parametrize(
    ("workplace_type", "expected"),
    [
        ("REMOTE", True),
        ("ONSITE", False),
        ("HYBRID", None),
        (" remote ", True),
        ("OnSite", False),
        ("SOMETHING_NEW", None),
        ("", None),
        (None, None),
        (1, None),
        (["REMOTE"], None),
    ],
)
def test_join_com_workplace_type_sets_is_remote(
    httpx_mock, workplace_type: object, expected: bool | None
) -> None:
    """The listing's ``workplaceType``: REMOTE and ONSITE set ``is_remote``;
    HYBRID, an unknown label and a value that is not text leave it unknown."""
    _company_page(httpx_mock)
    item = _item(1)
    item["workplaceType"] = workplace_type
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([item]))

    [job] = _scraper().fetch()

    assert job.is_remote is expected


@pytest.mark.parametrize(
    ("workplace_type", "expected"),
    [
        ("ONSITE", False),  # the listing's own label is not overridden
        ("REMOTE", True),
        (None, True),  # nothing on the listing: the detail page fills it
        ("SOMETHING_NEW", True),
    ],
)
def test_join_com_detail_page_only_fills_an_unknown_is_remote(
    httpx_mock, workplace_type: str | None, expected: bool
) -> None:
    """With detail pages on, a ``TELECOMMUTE`` JSON-LD marker sets
    ``is_remote`` only where the listing left it unknown."""
    _company_page(httpx_mock)
    item = _item(1)
    item["workplaceType"] = workplace_type
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([item]))
    posting = {
        "@type": "JobPosting",
        "description": "&lt;p&gt;Design things.&lt;/p&gt;",
        "jobLocationType": "TELECOMMUTE",
    }
    httpx_mock.add_response(
        url="https://join.com/companies/acme/jobs/1-designer",
        text=(
            '<html><script type="application/ld+json">'
            f"{json.dumps(posting)}</script></html>"
        ),
    )

    [job] = JoinComScraper("acme").fetch()

    assert job.description == "Design things."
    assert job.is_remote is expected


def test_join_com_follows_page_count_and_dedupes(httpx_mock) -> None:
    _company_page(httpx_mock)
    httpx_mock.add_response(
        method="POST",
        url=GRAPHQL,
        json=_listing([_item(1), _item(2)], page_count=2, row_count=3),
    )
    httpx_mock.add_response(
        method="POST",
        url=GRAPHQL,
        json=_listing([_item(2), _item(3)], page_count=2, row_count=3),
    )

    jobs = _scraper().fetch()

    assert [j.ats_id for j in jobs] == ["1", "2", "3"]
    assert [i["paginationPage"]["page"] for i in _graphql_inputs(httpx_mock)] == [1, 2]


def test_join_com_walks_past_an_all_null_page(httpx_mock) -> None:
    """A page of only null entries (stale search index) is skipped, not
    taken as the end of the listing."""
    _company_page(httpx_mock)
    for items in ([_item(1)], [None], [_item(3)]):
        httpx_mock.add_response(
            method="POST",
            url=GRAPHQL,
            json=_listing(items, page_count=3, row_count=3),
        )

    jobs = _scraper().fetch()

    assert [j.ats_id for j in jobs] == ["1", "3"]
    assert [i["paginationPage"]["page"] for i in _graphql_inputs(httpx_mock)] == [1, 2, 3]


def test_join_com_raises_on_empty_page_before_page_count(httpx_mock) -> None:
    _company_page(httpx_mock)
    httpx_mock.add_response(
        method="POST", url=GRAPHQL, json=_listing([_item(1)], page_count=3, row_count=3)
    )
    httpx_mock.add_response(
        method="POST", url=GRAPHQL, json=_listing([], page_count=3, row_count=3)
    )
    with pytest.raises(ScraperError, match="empty page 2 of 3"):
        _scraper().fetch()


def test_join_com_company_without_jobs_returns_empty(httpx_mock) -> None:
    _company_page(httpx_mock)
    httpx_mock.add_response(
        method="POST", url=GRAPHQL, json=_listing([], page_count=0)
    )
    assert _scraper().fetch() == []


def test_join_com_raises_when_row_count_has_no_items(httpx_mock) -> None:
    _company_page(httpx_mock)
    httpx_mock.add_response(
        method="POST", url=GRAPHQL, json=_listing([], page_count=1, row_count=4)
    )
    with pytest.raises(ScraperError, match="reported 4 jobs but returned none"):
        _scraper().fetch()


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (
            200,
            {
                "errors": [{"message": "Can not create a field mask."}],
                "data": {"publicJobs": None},
            },
        ),
        (200, {"data": None}),
        (200, {"data": {"publicJobs": {"items": []}}}),
        (200, {"data": {"publicJobs": {"pageInfo": {"pageCount": 1, "rowCount": 0}}}}),
        (200, [{"param": "pageSize", "msg": "Invalid value"}]),
        (200, _listing([{"title": "No id"}])),
        (400, {"errors": [{"message": "Field \"companyId\" was not provided."}]}),
    ],
    ids=[
        "graphql-errors",
        "null-data",
        "no-page-info",
        "no-items",
        "rest-error-shape",
        "item-without-id",
        "http-400",
    ],
)
def test_join_com_unreadable_listing_raises(httpx_mock, status, body) -> None:
    _company_page(httpx_mock)
    httpx_mock.add_response(method="POST", url=GRAPHQL, status_code=status, json=body)
    with pytest.raises(ScraperError):
        _scraper().fetch()


def test_join_com_resolves_id_without_domain_field(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://join.com/companies/acme",
        text='<html><script>{"company":{"id":"42","slug":"acme"}}</script></html>',
    )
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))
    assert [j.ats_id for j in _scraper().fetch()] == ["100"]
    assert _graphql_inputs(httpx_mock)[0]["companyId"] == 42


def _company_page_with_website(httpx_mock, url: object) -> None:
    company = {"id": 42, "name": "Acme GmbH", "domain": "acme", "desc": "We {build} things.", "url": url}
    httpx_mock.add_response(
        url="https://join.com/companies/acme",
        text=f"<html><script>{{\"company\":{json.dumps(company)}}}</script></html>",
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://acme.de", "http://acme.de/"),
        # The fragment of a single-page site is not part of the address.
        ("https://www.acme.de/#/", "https://www.acme.de/"),
        ("acme.de", "https://acme.de/"),
        ("https://join.com/companies/acme", None),
        ("", None),
        (None, None),
    ],
)
def test_join_com_jobs_carry_the_website_the_company_page_names(
    httpx_mock, url, expected
) -> None:
    _company_page_with_website(httpx_mock, url)
    httpx_mock.add_response(
        method="POST", url=GRAPHQL, json=_listing([_item(100), _item(101)])
    )

    jobs = _scraper().fetch()

    assert [None if j.company_website is None else str(j.company_website) for j in jobs] == [
        expected,
        expected,
    ]


def test_join_com_company_page_without_a_website_names_none(httpx_mock) -> None:
    _company_page(httpx_mock)
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))

    (job,) = _scraper().fetch()

    assert job.company_website is None


def test_join_com_404(httpx_mock) -> None:
    httpx_mock.add_response(url="https://join.com/companies/missing", status_code=404)
    with pytest.raises(CompanyNotFoundError):
        JoinComScraper("missing").fetch()


def test_join_com_deleted_company_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://join.com/companies/gone",
        status_code=410,
        text="<h3>Resource deleted</h3><div>(410)</div>",
    )
    with pytest.raises(CompanyNotFoundError, match="deleted"):
        JoinComScraper("gone").fetch()


def _company_page_with_search(
    httpx_mock, total: int, filters: str = "{}", headers: dict[str, str] | None = None
) -> None:
    items = ",".join(json.dumps(_item(100 + n)) for n in range(min(total, 5)))
    httpx_mock.add_response(
        url="https://join.com/companies/acme",
        headers=headers,
        text=(
            '<html><script>{"jobs":{"items":[' + items + '],"pagination":'
            '{"page":1,"pageCount":1,"pageSize":5,"perPage":5,"total":'
            f'{total}' + '},"filters":' + filters + ',"aggregations":[]},'
            '"company":{"id":42,"name":"Acme GmbH","domain":"acme"}}</script></html>'
        ),
    )


def test_join_com_company_whose_page_counts_no_job_is_not_queried(httpx_mock) -> None:
    _company_page_with_search(httpx_mock, 0)

    assert _scraper().fetch() == []
    assert httpx_mock.get_requests(method="POST", url=GRAPHQL) == []


def test_join_com_company_whose_page_counts_jobs_is_queried(httpx_mock) -> None:
    _company_page_with_search(httpx_mock, 1)
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))

    assert [job.ats_id for job in _scraper().fetch()] == ["100"]


def test_join_com_company_whose_page_search_is_filtered_is_queried(httpx_mock) -> None:
    # A filtered search may count none of the jobs the company lists.
    _company_page_with_search(httpx_mock, 0, filters='{"city":["Berlin"]}')
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))

    assert [job.ats_id for job in _scraper().fetch()] == ["100"]


def test_join_com_filtered_search_does_not_borrow_a_later_total(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://join.com/companies/acme",
        text=(
            '<html><script>{"jobs":{"items":[],"pagination":{"total":3},'
            '"filters":{"city":["Berlin"]}},"other":{"jobs":{"items":[],'
            '"pagination":{"total":0},"filters":{}}},'
            '"company":{"id":42,"name":"Acme GmbH","domain":"acme"}}</script></html>'
        ),
    )
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))

    assert [job.ats_id for job in _scraper().fetch()] == ["100"]


def test_join_com_company_whose_page_counts_an_unlisted_job_is_queried(httpx_mock) -> None:
    # The search index can count an entry it lists without its job.
    httpx_mock.add_response(
        url="https://join.com/companies/acme",
        text=(
            '<html><script>{"jobs":{"items":[],"pagination":{"page":1,"total":1},'
            '"filters":{}},"company":{"id":42,"name":"Acme GmbH","domain":"acme"}}'
            "</script></html>"
        ),
    )
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([], page_count=0))

    assert _scraper().fetch() == []
    assert len(httpx_mock.get_requests(method="POST", url=GRAPHQL)) == 1


def test_join_com_page_embedding_its_search_twice_counts_it_once(httpx_mock) -> None:
    search = '{"jobs":{"items":[],"pagination":{"page":1,"total":0},"filters":{}}}'
    httpx_mock.add_response(
        url="https://join.com/companies/acme",
        text=(
            f"<html><script>{search}</script><script>{search}</script><script>"
            '{"company":{"id":42,"name":"Acme GmbH","domain":"acme"}}</script></html>'
        ),
    )

    assert _scraper().fetch() == []
    assert httpx_mock.get_requests(method="POST", url=GRAPHQL) == []


def test_join_com_search_laid_out_with_spaces_is_read() -> None:
    from ats_scrapers.scrapers.join_com import _listed_total

    body = '"jobs": { "items": [ ], "pagination": { "page": 1, "total": 0 }, "filters": { } }'
    assert _listed_total(body) == 0


def test_join_com_page_with_a_second_search_is_queried(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://join.com/companies/acme",
        text=(
            '<html><script>{"jobs":{"items":[],"pagination":{"page":1,"total":0},'
            '"filters":{}},"more":{"jobs":{"items":[],"pagination":{"total":3,"page":1},'
            '"filters":{}}},"company":{"id":42,"name":"Acme GmbH","domain":"acme"}}'
            "</script></html>"
        ),
    )
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))

    assert [job.ats_id for job in _scraper().fetch()] == ["100"]


def test_join_com_page_with_a_search_laid_out_otherwise_is_queried(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://join.com/companies/acme",
        text=(
            '<html><script>{"jobs":{"items":[],"pagination":{"page":1,"total":0},'
            '"filters":{}},"more":{"jobs":{"pagination":{"total":3},"items":[]}},'
            '"company":{"id":42,"name":"Acme GmbH","domain":"acme"}}</script></html>'
        ),
    )
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))

    assert [job.ats_id for job in _scraper().fetch()] == ["100"]


def test_join_com_job_described_on_its_own_keeps_what_its_page_gives(httpx_mock) -> None:
    _company_page(httpx_mock)
    item = _item(1)
    item["workplaceType"] = None
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([item]))
    posting = {
        "@type": "JobPosting",
        "description": "&lt;p&gt;Design things.&lt;/p&gt;",
        "employmentType": "FULL_TIME",
        "jobLocationType": "TELECOMMUTE",
        "baseSalary": {
            "@type": "MonetaryAmount",
            "currency": "EUR",
            "value": {"@type": "QuantitativeValue", "minValue": 50000, "maxValue": 60000, "unitText": "YEAR"},
        },
    }
    page_data = {"pageData": {"job": {"id": 1, "title": "Designer", "status": "ONLINE"}}}
    httpx_mock.add_response(
        url="https://join.com/companies/acme/1-designer",
        text=(
            f'<html><script type="application/ld+json">{json.dumps(posting)}</script>'
            f'<script type="application/json" id="island-page-data">{json.dumps(page_data)}</script></html>'
        ),
    )
    scraper = _scraper()
    [job] = scraper.fetch()

    assert scraper.get_description(job) == "Design things."
    assert job.employment_type == "FULL_TIME"
    assert job.is_remote is True
    assert (job.salary_min, job.salary_max, job.salary_currency) == (50000, 60000, "EUR")


@pytest.mark.parametrize(
    ("workplace", "expected"),
    [("REMOTE", "remote"), ("ONSITE", "onsite"), ("HYBRID", "hybrid"), ("SOMETHING_NEW", None), (None, None)],
)
def test_join_com_workplace_type_is_kept(httpx_mock, workplace: object, expected: str | None) -> None:
    _company_page(httpx_mock)
    item = _item(1)
    item["workplaceType"] = workplace
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([item]))

    [job] = _scraper().fetch()

    assert job.workplace_type == expected


def _cached(seconds_ago: int) -> dict[str, str]:
    return {"cf-cache-status": "HIT", "age": str(seconds_ago)}


def _recorded(httpx_mock, total: int = 1, seconds_ago: int = 86_400) -> dict[str, str]:
    """The validators of a full read of a page cached ``seconds_ago``."""
    _company_page_with_search(httpx_mock, total, headers=_cached(seconds_ago))
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100 + n) for n in range(total)]))
    scraper = _scraper()
    scraper.fetch()
    assert scraper.validators is not None
    return scraper.validators


def test_join_com_full_read_records_when_its_page_was_cached(httpx_mock) -> None:
    validators = _recorded(httpx_mock)

    cached = datetime.strptime(validators["last_modified"], "%a, %d %b %Y %H:%M:%S GMT")
    assert abs(cached.replace(tzinfo=UTC).timestamp() - (time.time() - 86_400)) < 5
    assert validators["etag"].startswith('W/"join-search:listed:')


def test_join_com_page_cached_before_the_last_read_is_not_queried(httpx_mock) -> None:
    sent = _recorded(httpx_mock)
    _company_page_with_search(httpx_mock, 1, headers=_cached(86_400 + 4 * 3_600))
    scraper = JoinComScraper("acme", include_descriptions=False, validators=sent)

    with pytest.raises(NotModifiedError):
        scraper.fetch()

    assert len(httpx_mock.get_requests(method="POST", url=GRAPHQL)) == 1
    assert scraper.validators == sent


@pytest.mark.parametrize("headers", [_cached(3_600), {"cf-cache-status": "MISS"}, {}])
def test_join_com_page_refreshed_since_the_last_read_is_queried(httpx_mock, headers) -> None:
    sent = _recorded(httpx_mock)
    _company_page_with_search(httpx_mock, 1, headers=headers)
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))
    scraper = JoinComScraper("acme", include_descriptions=False, validators=sent)

    assert [job.ats_id for job in scraper.fetch()] == ["100"]
    assert len(httpx_mock.get_requests(method="POST", url=GRAPHQL)) == 2


def test_join_com_old_copy_showing_other_jobs_is_queried(httpx_mock) -> None:
    # The Age says the copy is old, but its search shows other jobs.
    sent = _recorded(httpx_mock, total=2)
    _company_page_with_search(httpx_mock, 1, headers=_cached(86_400 + 3_600))
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))
    scraper = JoinComScraper("acme", include_descriptions=False, validators=sent)

    assert [job.ats_id for job in scraper.fetch()] == ["100"]


@pytest.mark.parametrize("headers", [_cached(60), _cached(3_600), {"cf-cache-status": "MISS"}])
def test_join_com_page_cached_just_before_its_read_records_nothing(httpx_mock, headers) -> None:
    # A fresh copy may be ahead of the jobs query: the next read queries again.
    _company_page_with_search(httpx_mock, 1, headers=headers)
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))
    scraper = _scraper()

    scraper.fetch()

    assert scraper.validators is None


def test_join_com_page_counting_no_job_is_read_whole_with_validators(httpx_mock) -> None:
    sent = _recorded(httpx_mock)
    _company_page_with_search(httpx_mock, 0, headers=_cached(86_400 + 3_600))
    scraper = JoinComScraper("acme", include_descriptions=False, validators=sent)

    assert scraper.fetch() == []
    assert len(httpx_mock.get_requests(method="POST", url=GRAPHQL)) == 1


def test_join_com_read_short_of_null_entries_records_nothing(httpx_mock) -> None:
    # The search index was out of sync: the next read queries again.
    _company_page_with_search(httpx_mock, 2, headers=_cached(86_400))
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100), None]))
    scraper = _scraper()

    assert [job.ats_id for job in scraper.fetch()] == ["100"]
    assert scraper.validators is None


def test_join_com_read_repeating_a_job_across_pages_records_nothing(httpx_mock) -> None:
    # A job came in between the pages: one shifted out of both.
    _company_page_with_search(httpx_mock, 3, headers=_cached(86_400))
    for items in ([_item(100), _item(101)], [_item(101)]):
        httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing(items, page_count=2, row_count=3))
    scraper = _scraper()

    assert [job.ats_id for job in scraper.fetch()] == ["100", "101"]
    assert scraper.validators is None


def test_join_com_page_counting_jobs_the_query_does_not_give_records_nothing(httpx_mock) -> None:
    _company_page_with_search(httpx_mock, 1, headers=_cached(86_400))
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([], row_count=0))
    scraper = _scraper()

    assert scraper.fetch() == []
    assert scraper.validators is None


POSTING_PAGE = '<html><script type="application/ld+json">{"@type": "JobPosting", "description": "Design."}</script></html>'


@pytest.mark.parametrize(
    ("status", "text", "recorded"),
    [(200, POSTING_PAGE, True), (200, "<html></html>", False), (429, "", False)],
)
def test_join_com_read_whose_job_page_failed_records_nothing(httpx_mock, status, text, recorded) -> None:
    _company_page_with_search(httpx_mock, 1, headers=_cached(86_400))
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))
    httpx_mock.add_response(url="https://join.com/companies/acme/jobs/100-designer", status_code=status, text=text)
    scraper = JoinComScraper("acme")

    assert [job.ats_id for job in scraper.fetch()] == ["100"]
    assert (scraper.validators is not None) == recorded


def test_join_com_read_missing_a_job_its_page_shows_records_nothing(httpx_mock) -> None:
    # The page shows a job the query does not give yet: the next read queries again.
    _company_page_with_search(httpx_mock, 2, headers=_cached(86_400))
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))
    scraper = _scraper()

    assert [job.ats_id for job in scraper.fetch()] == ["100"]
    assert scraper.validators is None


def test_join_com_read_with_descriptions_queries_a_listing_only_record(httpx_mock) -> None:
    # A listing-only read took no job page: its record does not stand for one that does.
    sent = _recorded(httpx_mock)
    _company_page_with_search(httpx_mock, 1, headers=_cached(86_400 + 3_600))
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))
    httpx_mock.add_response(url="https://join.com/companies/acme/jobs/100-designer", text=POSTING_PAGE)
    scraper = JoinComScraper("acme", validators=sent)

    assert [job.ats_id for job in scraper.fetch()] == ["100"]


def test_join_com_record_older_than_a_day_is_queried(httpx_mock) -> None:
    # A closure join.com would not refresh the page for still shows within a day.
    sent = _recorded(httpx_mock)
    tag, _, _ = sent["etag"].rpartition("@")
    old = {**sent, "etag": f'{tag}@{int(time.time()) - 86_400 - 60}"'}
    _company_page_with_search(httpx_mock, 1, headers=_cached(86_400 + 3_600))
    httpx_mock.add_response(method="POST", url=GRAPHQL, json=_listing([_item(100)]))
    scraper = JoinComScraper("acme", include_descriptions=False, validators=old)

    assert [job.ats_id for job in scraper.fetch()] == ["100"]
    assert scraper.validators is not None and scraper.validators["etag"] != old["etag"]
