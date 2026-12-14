from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import ApplicantProScraper
from ats_scrapers.scrapers.base import ScraperRegistry

TENANT = "kirkhill"
DOMAIN_ID = "19218"
CAREERS_URL = f"https://{TENANT}.applicantpro.com/jobs/"
LISTING_URL = (
    f"https://{TENANT}.applicantpro.com/core/jobs/{DOMAIN_ID}"
    "?getParams=%7B%7D"
)
DETAIL_URL = (
    f"https://{TENANT}.applicantpro.com/core/jobs/{DOMAIN_ID}/4124648/job-details"
)
FILTERS_URL = (
    f"https://{TENANT}.applicantpro.com/core/jobs/{DOMAIN_ID}/search-filters/all"
    f"?domainId={DOMAIN_ID}&showLocation=1"
)


def _query_url(params: dict[str, object]) -> str:
    return str(httpx.URL(
        f"https://{TENANT}.applicantpro.com/core/jobs/{DOMAIN_ID}",
        params={"getParams": json.dumps(params, separators=(",", ":"))},
    ))


def _portal() -> str:
    return """
    <html>
      <head><title>Job Listings - Kirkhill Inc. Jobs</title></head>
      <body>
        <job-listings></job-listings>
        <script>
          const app = { componentData: { domainId : 19218 } };
        </script>
      </body>
    </html>
    """


def _job(job_id: int = 4124648) -> dict[str, object]:
    return {
        "id": job_id,
        "title": "Project Engineer",
        "city": "Brea",
        "subdomain": TENANT,
        "iso3": "USA",
        "abbreviation": "CA",
        "classification": "Operations",
        "siteId": 19218,
        "startDateRef": "Jun 22, 2026",
        "endDateRef": "Jun 22, 2031",
        "untilFilled": 1,
        "orgTitle": "Engineering",
        "parentTitle": "Product",
        "domainName": "applicantpro.com",
        "stateName": "California",
        "workplaceType": "Onsite",
        "employmentType": "Full Time",
        "jobCategory": None,
        "customCategory": None,
        "payRate": None,
        "payType": "Salary",
        "payTypeFrame": "per year",
        "payDetails": "DOE",
        "minSalary": "110,000",
        "maxSalary": "140,000",
        "jobLocation": "Brea, CA, USA, 92821",
        "streetAddress": "",
        "chatToApplyEnabled": "0",
        "jobUrl": f"https://{TENANT}.applicantpro.com/jobs/{job_id}",
    }


def _listing(
    jobs: list[dict[str, object]],
    *,
    count: int | None = None,
) -> dict[str, object]:
    return {
        "success": True,
        "message": "This is where the full jobs list will show",
        "data": {
            "jobs": jobs,
            "jobCount": len(jobs) if count is None else count,
            "jobInfoOrder": {"locations": 1, "employmentTypes": 2},
        },
    }


def _detail(job_id: int = 4124648) -> dict[str, object]:
    return {
        "success": True,
        "message": "",
        "data": {
            "id": job_id,
            "title": "Project Engineer",
            "city": "Brea",
            "benefits": "Medical, dental, and vision",
            "siteId": 19218,
            "startDateRef": "22-Jun-2026",
            "endDateRef": "22-Jun-2031",
            "description": "<p>Fallback description.</p>",
            "advertisingDescriptionHtml": (
                "<h2>Summary</h2><p>Lead <strong>aircraft</strong> "
                "product development.</p>"
            ),
            "hideFromIndeed": 0,
            "untilFilled": 1,
        },
    }


def _mock_listing(httpx_mock, jobs: list[dict[str, object]]) -> None:
    httpx_mock.add_response(url=CAREERS_URL, text=_portal())
    httpx_mock.add_response(url=LISTING_URL, json=_listing(jobs))


def test_registry_resolves_applicantpro() -> None:
    assert ScraperRegistry.get(ATSType.APPLICANTPRO) is ApplicantProScraper


def test_fetches_structured_public_jobs(httpx_mock) -> None:
    _mock_listing(httpx_mock, [_job()])
    httpx_mock.add_response(url=DETAIL_URL, json=_detail())

    job = ApplicantProScraper(TENANT).fetch()[0]

    assert job.ats_type is ATSType.APPLICANTPRO
    assert job.ats_id == "kirkhill:4124648"
    assert job.title == "Project Engineer"
    assert job.company == "Kirkhill Inc."
    assert str(job.url) == "https://kirkhill.applicantpro.com/jobs/4124648"
    assert str(job.apply_url) == str(job.url)
    assert job.location == "Brea, CA, USA, 92821"
    assert job.country_iso == "US"
    assert job.region == "North America"
    assert job.is_remote is False
    assert job.workplace_type == "onsite"
    assert job.salary_currency == "USD"
    assert job.salary_period == "YEAR"
    assert job.salary_min == 110_000
    assert job.salary_max == 140_000
    assert job.salary_summary == "110,000 - 140,000 per year"
    assert job.employment_type == "FULL_TIME"
    assert job.commitment == "Full Time"
    assert job.department == "Engineering"
    assert job.team == "Product"
    assert job.requisition_id == "4124648"
    assert job.description == "Summary\nLead aircraft product development."
    assert job.posted_at == datetime(2026, 6, 22, tzinfo=UTC)
    assert job.language is None
    assert job.raw == {
        "domain_id": DOMAIN_ID,
        "site_id": 19218,
        "country_iso3": "USA",
        "end_date": "Jun 22, 2031",
        "until_filled": 1,
        "classification": "Operations",
        "workplace_type": "Onsite",
        "pay_details": "DOE",
        "benefits": "Medical, dental, and vision",
        "hide_from_indeed": 0,
    }


def test_listing_only_mode_skips_details(httpx_mock) -> None:
    _mock_listing(httpx_mock, [_job()])

    job = ApplicantProScraper(
        TENANT,
        include_descriptions=False,
        company_name="Kirkhill",
    ).fetch()[0]

    assert job.company == "Kirkhill"
    assert job.description is None
    assert job.ats_id == "kirkhill:4124648"


def test_remote_canadian_job_maps_geography_and_salary(httpx_mock) -> None:
    item = _job()
    item.update(
        iso3="CAN",
        abbreviation="ON",
        jobLocation="Toronto, ON, CAN",
        workplaceType="Remote",
        employmentType="Contract",
        payType="Hourly",
        payTypeFrame="per hour",
        minSalary="75",
        maxSalary="95",
    )
    _mock_listing(httpx_mock, [item])

    job = ApplicantProScraper(TENANT, include_descriptions=False).fetch()[0]

    assert job.country_iso == "CA"
    assert job.region == "North America"
    assert job.is_remote is True
    assert job.workplace_type == "remote"
    assert job.salary_currency == "CAD"
    assert job.salary_period == "HOUR"
    assert job.employment_type == "CONTRACT"


@pytest.mark.parametrize(
    ("pay_type", "frame", "low", "high", "period"),
    [
        # Recorded: an hourly-paid (non-exempt) role listed with a yearly range.
        ("Hourly", "per year", "80000", "110000", "YEAR"),
        ("Hourly", "per hour", "30", "40", "HOUR"),
        ("Salary", "per year", "68000", "95000", "YEAR"),
        ("Hourly", "", "30", "40", "HOUR"),
    ],
)
def test_frame_sets_the_salary_period_before_the_pay_type(
    httpx_mock, pay_type: str, frame: str, low: str, high: str, period: str,
) -> None:
    item = _job()
    item.update(payType=pay_type, payTypeFrame=frame, minSalary=low, maxSalary=high)
    _mock_listing(httpx_mock, [item])

    job = ApplicantProScraper(TENANT, include_descriptions=False).fetch()[0]

    assert job.salary_period == period
    assert (job.salary_min, job.salary_max) == (float(low), float(high))


def test_escaped_text_is_decoded(httpx_mock) -> None:
    # Recorded: the portal escapes some titles and places, not others.
    escaped = _job(4060266)
    escaped.update(
        title="Civil Engineer (PE) - Municipal &amp; Land Development",
        jobLocation="Fort Osage Career &amp; Tech Center, North Twyman Road, Independence, MO, USA",
        payDetails="DOE &amp; certifications",
    )
    plain = _job(4060267)
    plain.update(title="A&P Mechanic - MD87 Tanker Crew Chief", payDetails="Sales&copy bonus")
    _mock_listing(httpx_mock, [escaped, plain])

    first, second = ApplicantProScraper(TENANT, include_descriptions=False).fetch()

    assert first.title == "Civil Engineer (PE) - Municipal & Land Development"
    assert first.location == (
        "Fort Osage Career & Tech Center, North Twyman Road, Independence, MO, USA"
    )
    assert second.title == "A&P Mechanic - MD87 Tanker Crew Chief"
    assert first.salary_summary == "110,000 - 140,000 per year (DOE & certifications)"
    assert second.salary_summary == "110,000 - 140,000 per year (Sales&copy bonus)"


def test_euro_salary_uses_mapped_currency(httpx_mock) -> None:
    item = _job()
    item.update(
        iso3="DEU",
        abbreviation="BE",
        jobLocation="Berlin, DEU",
        minSalary="80,000",
        maxSalary="100,000",
    )
    _mock_listing(httpx_mock, [item])

    job = ApplicantProScraper(
        TENANT,
        include_descriptions=False,
    ).fetch()[0]

    assert job.country_iso == "DE"
    assert job.region == "Europe"
    assert job.salary_currency == "EUR"
    assert job.salary_min == 80_000
    assert job.salary_max == 100_000


def test_valid_additional_iso3_code_is_preserved_and_mapped(
    httpx_mock,
) -> None:
    item = _job()
    item.update(
        iso3="ARG",
        abbreviation="C",
        jobLocation="Buenos Aires, ARG",
        minSalary=None,
        maxSalary=None,
        payTypeFrame=None,
        payDetails=None,
    )
    _mock_listing(httpx_mock, [item])

    job = ApplicantProScraper(
        TENANT,
        include_descriptions=False,
    ).fetch()[0]

    assert job.country_iso == "AR"
    assert job.region == "South America"
    assert job.raw["country_iso3"] == "ARG"


@pytest.mark.parametrize(
    ("iso3", "iso2", "region", "currency"),
    [
        ("BFA", "BF", "Africa", "XOF"),
        ("BMU", "BM", "North America", "BMD"),
        ("BOL", "BO", "South America", "BOB"),
        ("ISL", "IS", "Europe", "ISK"),
        ("JOR", "JO", "Asia", "JOD"),
        ("LBN", "LB", "Asia", "LBP"),
        ("MAR", "MA", "Africa", "MAD"),
        ("MLI", "ML", "Africa", "XOF"),
        ("MNP", "MP", "Oceania", "USD"),
        ("MWI", "MW", "Africa", "MWK"),
        ("PAK", "PK", "Asia", "PKR"),
        ("PRI", "PR", "North America", "USD"),
        ("SLE", "SL", "Africa", "SLE"),
        ("SLV", "SV", "North America", "USD"),
        ("TZA", "TZ", "Africa", "TZS"),
        ("UKR", "UA", "Europe", "UAH"),
    ],
)
def test_all_observed_iso3_codes_map_to_region_and_currency(
    httpx_mock,
    iso3: str,
    iso2: str,
    region: str,
    currency: str,
) -> None:
    item = _job()
    item.update(
        iso3=iso3,
        jobLocation=f"Example, {iso3}",
        minSalary="10",
        maxSalary="20",
    )
    _mock_listing(httpx_mock, [item])

    job = ApplicantProScraper(TENANT, include_descriptions=False).fetch()[0]

    assert job.country_iso == iso2
    assert job.region == region
    assert job.salary_currency == currency


def test_no_compensation_emits_no_currency_or_period_only_summary(
    httpx_mock,
) -> None:
    item = _job()
    item.update(
        minSalary=None,
        maxSalary=None,
        payTypeFrame="per year",
        payDetails=None,
    )
    _mock_listing(httpx_mock, [item])

    job = ApplicantProScraper(
        TENANT,
        include_descriptions=False,
    ).fetch()[0]

    assert job.salary_currency is None
    assert job.salary_period is None
    assert job.salary_min is None
    assert job.salary_max is None
    assert job.salary_summary is None
    assert job.salary is None


def test_salary_in_a_country_added_to_the_currency_table_is_kept(
    httpx_mock,
) -> None:
    item = _job()
    item.update(
        iso3="GHA",
        jobLocation="Accra, GHA",
        minSalary="60,000",
        maxSalary="80,000",
        payTypeFrame="per year",
        payDetails=None,
    )
    _mock_listing(httpx_mock, [item])

    job = ApplicantProScraper(TENANT, include_descriptions=False).fetch()[0]

    assert job.country_iso == "GH"
    assert job.salary_currency == "GHS"
    assert job.salary_period == "YEAR"
    assert job.salary_min == 60_000
    assert job.salary_max == 80_000
    assert job.salary_summary == "60,000 - 80,000 per year"
    assert job.salary is not None


def test_salary_where_the_currency_cannot_be_told_keeps_the_summary_only(
    httpx_mock,
) -> None:
    # Panama has two currencies in tender, so it is not in the table.
    item = _job()
    item.update(
        iso3="PAN",
        jobLocation="Panama City, PAN",
        minSalary="60,000",
        maxSalary="80,000",
        payTypeFrame="per year",
        payDetails=None,
    )
    _mock_listing(httpx_mock, [item])

    job = ApplicantProScraper(TENANT, include_descriptions=False).fetch()[0]

    assert job.country_iso == "PA"
    assert job.salary_currency is None
    assert job.salary_period is None
    assert job.salary_min is None
    assert job.salary_max is None
    assert job.salary_summary == "60,000 - 80,000 per year"
    assert job.salary is None


def test_boolean_job_count_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=CAREERS_URL, text=_portal())
    payload = _listing([_job()])
    payload["data"]["jobCount"] = True
    httpx_mock.add_response(url=LISTING_URL, json=payload)

    with pytest.raises(ScraperError, match="expected True jobs"):
        ApplicantProScraper(TENANT, include_descriptions=False).fetch()


def test_empty_active_listing_returns_empty(httpx_mock) -> None:
    _mock_listing(httpx_mock, [])

    assert ApplicantProScraper(TENANT).fetch() == []


def test_count_mismatch_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=CAREERS_URL, text=_portal())
    httpx_mock.add_response(url=LISTING_URL, json=_listing([_job()], count=2))
    httpx_mock.add_response(url=FILTERS_URL, json={"sort": [{"id": "", "text": "Sort By"}]})

    with pytest.raises(ScraperError, match="expected 2 jobs, received 1"):
        ApplicantProScraper(TENANT).fetch()


def test_more_jobs_than_the_count_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=CAREERS_URL, text=_portal())
    httpx_mock.add_response(url=LISTING_URL, json=_listing([_job(1), _job(2)], count=1))

    with pytest.raises(ScraperError, match="expected 1 jobs, received 2"):
        ApplicantProScraper(TENANT, include_descriptions=False).fetch()


def _facets(states: list[int], cities: list[str]) -> dict[str, object]:
    blank = {"id": "", "text": ""}
    return {
        "city": [blank, *({"id": city, "text": city} for city in cities)],
        "stateId": [blank, *({"id": state, "text": str(state)} for state in states)],
        "sort": [blank, {"id": "job_title", "text": "Job Title"}, {"id": "city", "text": "City"}],
    }


def test_board_past_the_list_cap_is_read_by_state(httpx_mock) -> None:
    httpx_mock.add_response(url=CAREERS_URL, text=_portal())
    httpx_mock.add_response(url=LISTING_URL, json=_listing([_job(1), _job(2)], count=5))
    httpx_mock.add_response(url=FILTERS_URL, json=_facets([6, 36], []))
    httpx_mock.add_response(
        url=_query_url({"stateId": 6}), json=_listing([_job(1), _job(3)]),
    )
    httpx_mock.add_response(
        url=_query_url({"stateId": 36}), json=_listing([_job(4)]),
    )
    # The job filed under no state is listed by a sorted query only.
    httpx_mock.add_response(
        url=_query_url({"sort": "job_title"}), json=_listing([_job(1), _job(2)], count=5),
    )
    httpx_mock.add_response(
        url=_query_url({"sort": "city"}), json=_listing([_job(5), _job(1)], count=5),
    )

    jobs = ApplicantProScraper(TENANT, include_descriptions=False).fetch()

    assert sorted(job.requisition_id for job in jobs) == ["1", "2", "3", "4", "5"]


def test_state_past_the_list_cap_is_read_by_city(httpx_mock) -> None:
    httpx_mock.add_response(url=CAREERS_URL, text=_portal())
    httpx_mock.add_response(url=LISTING_URL, json=_listing([_job(1)], count=3))
    httpx_mock.add_response(url=FILTERS_URL, json=_facets([36], ["Akron", "Dayton"]))
    httpx_mock.add_response(
        url=_query_url({"stateId": 36}), json=_listing([_job(1)], count=3),
    )
    httpx_mock.add_response(
        url=_query_url({"stateId": 36, "city": "Akron"}), json=_listing([_job(1), _job(2)]),
    )
    httpx_mock.add_response(
        url=_query_url({"stateId": 36, "city": "Dayton"}), json=_listing([_job(3)]),
    )

    jobs = ApplicantProScraper(TENANT, include_descriptions=False).fetch()

    assert sorted(job.requisition_id for job in jobs) == ["1", "2", "3"]


def _listing_queries(httpx_mock) -> list[dict[str, object]]:
    return [
        json.loads(request.url.params["getParams"])
        for request in httpx_mock.get_requests()
        if "getParams" in request.url.params
    ]


def test_states_are_not_read_once_the_board_is_complete(httpx_mock) -> None:
    httpx_mock.add_response(url=CAREERS_URL, text=_portal())
    httpx_mock.add_response(url=LISTING_URL, json=_listing([_job(1), _job(2)], count=3))
    httpx_mock.add_response(url=FILTERS_URL, json=_facets([6, 36], ["Akron"]))
    httpx_mock.add_response(url=_query_url({"stateId": 6}), json=_listing([_job(3)]))

    jobs = ApplicantProScraper(TENANT, include_descriptions=False).fetch()

    assert sorted(job.requisition_id for job in jobs) == ["1", "2", "3"]
    assert _listing_queries(httpx_mock) == [{}, {"stateId": 6}]


def test_cities_are_not_read_once_the_state_is_complete(httpx_mock) -> None:
    httpx_mock.add_response(url=CAREERS_URL, text=_portal())
    httpx_mock.add_response(url=LISTING_URL, json=_listing([_job(1)], count=5))
    httpx_mock.add_response(
        url=FILTERS_URL, json=_facets([36, 6], ["Akron", "Dayton", "Toledo"]),
    )
    httpx_mock.add_response(
        url=_query_url({"stateId": 36}), json=_listing([_job(1)], count=3),
    )
    httpx_mock.add_response(
        url=_query_url({"stateId": 36, "city": "Akron"}), json=_listing([_job(1), _job(2)]),
    )
    httpx_mock.add_response(
        url=_query_url({"stateId": 36, "city": "Dayton"}), json=_listing([_job(3)]),
    )
    httpx_mock.add_response(
        url=_query_url({"stateId": 6}), json=_listing([_job(4), _job(5)]),
    )

    jobs = ApplicantProScraper(TENANT, include_descriptions=False).fetch()

    assert sorted(job.requisition_id for job in jobs) == ["1", "2", "3", "4", "5"]
    assert {"stateId": 36, "city": "Toledo"} not in _listing_queries(httpx_mock)
    assert {"stateId": 6, "city": "Akron"} not in _listing_queries(httpx_mock)


def test_duplicate_job_ids_fail_closed(httpx_mock) -> None:
    _mock_listing(httpx_mock, [_job(), _job()])

    with pytest.raises(ScraperError, match="duplicate job id"):
        ApplicantProScraper(TENANT, include_descriptions=False).fetch()


def test_job_disappearing_before_detail_is_dropped(httpx_mock) -> None:
    _mock_listing(httpx_mock, [_job()])
    httpx_mock.add_response(url=DETAIL_URL, status_code=404)

    assert ApplicantProScraper(TENANT).fetch() == []


def test_transient_detail_failure_retains_listing_data(httpx_mock) -> None:
    _mock_listing(httpx_mock, [_job()])
    for _ in range(3):
        httpx_mock.add_response(url=DETAIL_URL, status_code=500)

    job = ApplicantProScraper(TENANT).fetch()[0]

    assert job.ats_id == "kirkhill:4124648"
    assert job.description is None


def test_unsuccessful_detail_payload_fails_closed(httpx_mock) -> None:
    _mock_listing(httpx_mock, [_job()])
    httpx_mock.add_response(
        url=DETAIL_URL,
        json={"success": False, "data": None},
    )

    with pytest.raises(ScraperError, match="unsuccessful detail"):
        ApplicantProScraper(TENANT).fetch()


def test_non_json_detail_answer_retains_listing_data(httpx_mock) -> None:
    _mock_listing(httpx_mock, [_job()])
    httpx_mock.add_response(
        url=DETAIL_URL,
        text="<html>maintenance</html>",
    )

    job = ApplicantProScraper(TENANT).fetch()[0]

    assert job.ats_id == "kirkhill:4124648"
    assert job.title == "Project Engineer"
    assert job.description is None


def test_detail_id_mismatch_fails_closed(httpx_mock) -> None:
    _mock_listing(httpx_mock, [_job()])
    httpx_mock.add_response(url=DETAIL_URL, json=_detail(999))

    with pytest.raises(ScraperError, match="did not match"):
        ApplicantProScraper(TENANT).fetch()


def test_missing_public_portal_maps_to_company_not_found(httpx_mock) -> None:
    httpx_mock.add_response(
        url=CAREERS_URL,
        text="<html><title>ApplicantPro</title></html>",
    )

    with pytest.raises(CompanyNotFoundError):
        ApplicantProScraper(TENANT).fetch()


def test_404_maps_to_company_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=CAREERS_URL, status_code=404)

    with pytest.raises(CompanyNotFoundError):
        ApplicantProScraper(TENANT).fetch()
