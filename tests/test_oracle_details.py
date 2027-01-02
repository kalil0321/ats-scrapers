"""Oracle ``get_details`` on recorded answers: a live requisition, one no
longer posted (200 with an empty ``items`` list, or with a record that has no
posting start) and a refused request."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers.oracle import OracleScraper

FIXTURES = Path(__file__).parent / "fixtures" / "oracle_details"

SLUG = "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001"
DESCRIPTION = (
    "https://jpmc.fa.oraclecloud.com/hcmRestApi/resources/latest/"
    "recruitingCEJobRequisitionDetails?finder=ById%3BId%3D{id}&onlyData=true"
)
DETAIL = DESCRIPTION + "&expand=secondaryLocations"
LIVE_ID = "210630654"
# Open in 2024, no longer posted.
CLOSED_ID = "210531572"


def _job(source_id: str = LIVE_ID, **fields: Any) -> Job:
    """A job as a caller holds it from an earlier listing: no raw payload."""
    values: dict[str, Any] = {
        "url": f"{SLUG}/job/{source_id}",
        "title": "Java Developer",
        "company": "JPMorgan Chase",
        "ats_type": ATSType.ORACLE,
        "ats_id": f"jpmc.fa.oraclecloud.com:{source_id}",
        "location": "Shanghai, China",
        "fetched_at": datetime(2026, 12, 1, tzinfo=UTC),
    }
    return Job(**{**values, **fields})


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def _live() -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(_fixture("live.json"))
    return payload


def test_live_posting_is_returned_filled_from_its_url_and_id(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=_live())
    job = _job()
    before = job.model_copy(deep=True)

    result = OracleScraper(SLUG).get_details(job)

    assert result.title == (
        "Asset Management - Java Developer, Operations Technology - Associate/Vice President"
    )
    assert result.location == "Shanghai, China"
    assert result.country_iso == "CN"
    assert result.team == "Software Engineering"
    assert result.employment_type == "FULL_TIME"
    assert result.commitment == "Full time"
    assert result.posted_at == datetime(2026, 12, 1, 7, 53, 12, tzinfo=UTC)
    assert result.application_deadline is None
    assert result.description is not None
    assert result.description.startswith(
        "**Job Responsibilities**\n\n* Responsible for managing and developing core module projects"
    )
    assert "J.P. Morgan is a global leader" not in result.description
    # RequisitionId is Oracle's internal key, not the posting's number.
    assert result.requisition_id is None
    assert result.raw is not None
    assert result.raw["oracle_id"] == LIVE_ID
    assert result.raw["JobFunction"] == "Technology"
    assert result.raw["PrimaryLocationCountry"] == "CN"
    kept = ("url", "company", "ats_id", "global_id", "fetched_at")
    assert [getattr(result, name) for name in kept] == [getattr(job, name) for name in kept]
    assert job == before


def test_every_place_of_a_multi_country_posting(httpx_mock) -> None:
    base = "https://ebwg.fa.us2.oraclecloud.com"
    httpx_mock.add_response(
        url=(
            f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
            "?finder=ById%3BId%3D19624&onlyData=true&expand=secondaryLocations"
        ),
        json=json.loads(_fixture("multi_place.json")),
    )
    job = _job(
        "19624",
        url=f"{base}/hcmUI/CandidateExperience/en/sites/CX/job/19624",
        ats_id="ebwg.fa.us2.oraclecloud.com:19624",
        location="Omaha, NE, United States",
    )

    result = OracleScraper(f"{base}/hcmUI/CandidateExperience/en/sites/CX").get_details(job)

    assert [(p.label, p.country_iso, p.is_primary) for p in result.locations or []] == [
        ("Omaha, NE, United States", "US", True),
        ("Timisoara, Timis, Romania", "RO", False),
        ("Norcross, GA, United States", "US", False),
    ]
    assert result.location == (
        "Omaha, NE, United States; Timisoara, Timis, Romania; Norcross, GA, United States"
    )
    assert result.country_iso == "US"
    assert result.workplace_type == "hybrid"
    assert result.application_deadline == datetime(2026, 12, 31, 22, 55, tzinfo=UTC)


def test_detail_is_one_request_without_a_site_number(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=_live())

    OracleScraper(SLUG).get_details(_job())

    [request] = httpx_mock.get_requests()
    assert request.url.params["finder"] == f"ById;Id={LIVE_ID}"


def test_posting_end_date_is_the_application_deadline(httpx_mock) -> None:
    payload = _live()
    payload["items"][0]["ExternalPostedEndDate"] = "2026-12-31T23:00:00+00:00"
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=payload)

    result = OracleScraper(SLUG).get_details(_job())

    assert result.application_deadline == datetime(2026, 12, 31, 23, tzinfo=UTC)


def test_posting_no_longer_posted_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(id=CLOSED_ID), text=_fixture("closed.json"))

    with pytest.raises(PostingClosedError, match=CLOSED_ID):
        OracleScraper(SLUG).get_details(_job(CLOSED_ID))


def test_record_of_a_requisition_no_longer_posted_is_closed(httpx_mock) -> None:
    base = "https://ecvz.fa.us2.oraclecloud.com"
    httpx_mock.add_response(json=json.loads(_fixture("unposted.json")))
    job = _job(
        "63162",
        url=f"{base}/hcmUI/CandidateExperience/en/sites/CX_1/job/63162",
        ats_id="ecvz.fa.us2.oraclecloud.com:63162",
    )

    with pytest.raises(PostingClosedError, match="63162"):
        OracleScraper(f"{base}/hcmUI/CandidateExperience/en/sites/CX_1").get_details(job)


def test_unposted_record_of_another_requisition_closes_nothing(httpx_mock) -> None:
    httpx_mock.add_response(json=json.loads(_fixture("unposted.json")))

    with pytest.raises(DetailFetchError, match="does not name it") as caught:
        OracleScraper(SLUG).get_details(_job())

    assert not isinstance(caught.value, PostingClosedError)


@pytest.mark.parametrize("change", [
    {"ApplyWhenNotPostedFlag": True},
    {"ApplyWhenNotPostedFlag": False, "ExternalPostedStartDate": None},
    {"ExternalPostedStartDate": None},
])
def test_only_both_signs_together_say_a_requisition_is_not_posted(httpx_mock, change) -> None:
    payload = _live()
    payload["items"][0].pop("ApplyWhenNotPostedFlag", None)
    payload["items"][0].update(change)
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=payload)

    assert OracleScraper(SLUG).get_details(_job()).title


def test_a_flagged_record_without_the_start_field_is_live(httpx_mock) -> None:
    payload = _live()
    payload["items"][0]["ApplyWhenNotPostedFlag"] = True
    del payload["items"][0]["ExternalPostedStartDate"]
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=payload)

    assert OracleScraper(SLUG).get_details(_job()).title


@pytest.mark.parametrize("status", [429, 503])
def test_refused_detail_is_a_fetch_error_without_retry(httpx_mock, status) -> None:
    # Synthesized: no 429 or 5xx could be provoked at a gentle rate.
    httpx_mock.add_response(
        url=DETAIL.format(id=LIVE_ID), status_code=status, text="Service Unavailable"
    )

    with pytest.raises(DetailFetchError) as caught:
        OracleScraper(SLUG).get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.body == "Service Unavailable"
    assert caught.value.url == DETAIL.format(id=LIVE_ID)
    assert len(httpx_mock.get_requests()) == 1


def test_error_body_is_kept(httpx_mock) -> None:
    body = _fixture("bad_request.txt")
    # Refused with the places, then without them.
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), status_code=400, text=body)
    httpx_mock.add_response(url=DESCRIPTION.format(id=LIVE_ID), status_code=400, text=body)

    with pytest.raises(DetailFetchError) as caught:
        OracleScraper(SLUG).get_details(_job())

    assert caught.value.status_code == 400
    assert caught.value.body == body
    assert caught.value.error_code is None
    assert caught.value.url == DESCRIPTION.format(id=LIVE_ID)


# Oracle's answer to an expand naming a child the tenant does not have.
EXPAND_REFUSED = "URL request parameter expand with value secondaryLocations is not valid."


def test_a_tenant_refusing_the_places_is_read_without_them(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), status_code=400, text=EXPAND_REFUSED)
    httpx_mock.add_response(url=DESCRIPTION.format(id=LIVE_ID), json=_live(), is_reusable=True)
    scraper = OracleScraper(SLUG)

    first = scraper.get_details(_job())
    second = scraper.get_details(_job())

    assert first.location == second.location == "Shanghai, China"
    assert first.country_iso == "CN"
    # The second read asks without the places at once.
    expands = [request.url.params.get("expand") for request in httpx_mock.get_requests()]
    assert expands == ["secondaryLocations", None, None]


def test_another_refusal_is_retried_without_the_places_once(httpx_mock) -> None:
    body = _fixture("bad_request.txt")
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), status_code=400, text=body)
    httpx_mock.add_response(url=DESCRIPTION.format(id=LIVE_ID), json=_live())
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=_live())
    scraper = OracleScraper(SLUG)

    assert scraper.get_details(_job()).country_iso == "CN"
    assert scraper.get_details(_job()).country_iso == "CN"

    expands = [request.url.params.get("expand") for request in httpx_mock.get_requests()]
    assert expands == ["secondaryLocations", None, "secondaryLocations"]


def test_a_read_without_the_places_keeps_the_jobs_places(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), status_code=400, text=EXPAND_REFUSED)
    httpx_mock.add_response(url=DESCRIPTION.format(id=LIVE_ID), json=_live())
    places = [
        JobLocation(label="Shanghai, China", country_iso="CN", is_primary=True),
        JobLocation(label="Singapore", country_iso="SG", is_primary=False),
    ]
    job = _job(location="Shanghai, China; Singapore", locations=places, country_iso="CN")

    result = OracleScraper(SLUG).get_details(job)

    assert result.location == "Shanghai, China; Singapore"
    assert result.locations == places
    assert result.country_iso == "CN"
    assert result.team == "Software Engineering"


def test_a_refusal_without_the_places_too_is_not_remembered(httpx_mock) -> None:
    body = _fixture("bad_request.txt")
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), status_code=400, text=body)
    httpx_mock.add_response(url=DESCRIPTION.format(id=LIVE_ID), status_code=400, text=body)
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=_live())
    scraper = OracleScraper(SLUG)

    with pytest.raises(DetailFetchError):
        scraper.get_details(_job())

    assert scraper.get_details(_job()).country_iso == "CN"


def test_unreadable_answer_is_a_fetch_error(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), text="<html>Maintenance</html>")

    with pytest.raises(DetailFetchError, match="unreadable body") as caught:
        OracleScraper(SLUG).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.body == "<html>Maintenance</html>"


def test_transport_error_is_a_fetch_error_without_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=DETAIL.format(id=LIVE_ID))

    with pytest.raises(DetailFetchError) as caught:
        OracleScraper(SLUG).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectError)
    assert len(httpx_mock.get_requests()) == 1


def test_job_of_another_tenant_is_not_read_as_closed(httpx_mock) -> None:
    job = _job(ats_id=f"other.fa.us2.oraclecloud.com:{LIVE_ID}")

    with pytest.raises(DetailFetchError) as caught:
        OracleScraper(SLUG).get_details(job)

    assert caught.value.status_code is None
    assert not httpx_mock.get_requests()


def test_tenant_comes_from_the_job_url_when_the_slug_is_not_one(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=_live())

    result = OracleScraper("jpmc").get_details(_job())

    assert result.team == "Software Engineering"


def test_a_known_description_is_kept_over_the_employers_boilerplate(httpx_mock) -> None:
    payload = _live()
    for key in ("ExternalDescriptionStr", "ExternalQualificationsStr", "ExternalResponsibilitiesStr"):
        payload["items"][0][key] = None
    payload["items"][0]["ShortDescriptionStr"] = None
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=payload)

    result = OracleScraper(SLUG).get_details(_job(description="Build trading systems."))

    assert result.description == "Build trading systems."


def test_a_known_full_text_wins_over_the_records_summary(httpx_mock) -> None:
    payload = _live()
    for key in ("ExternalDescriptionStr", "ExternalQualificationsStr", "ExternalResponsibilitiesStr"):
        payload["items"][0][key] = None
    payload["items"][0]["ShortDescriptionStr"] = "Join our team."
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=payload)
    full = "Build trading systems for the asset management desk, in Java and Kotlin."

    result = OracleScraper(SLUG).get_details(_job(description=full))

    assert result.description == full


def test_the_records_own_sections_replace_a_known_text(httpx_mock) -> None:
    payload = _live()
    payload["items"][0]["ShortDescriptionStr"] = "Join our team."
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=payload)

    result = OracleScraper(SLUG).get_details(_job(description="An older text."))

    assert result.description is not None
    assert "Responsible for managing and developing core" in result.description
    assert "An older text." not in result.description


def test_an_empty_location_keeps_the_known_one(httpx_mock) -> None:
    payload = _live()
    payload["items"][0]["PrimaryLocation"] = ""
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=payload)

    result = OracleScraper(SLUG).get_details(_job())

    assert result.location == "Shanghai, China"


def test_an_upper_case_host_in_the_id_is_the_same_tenant(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=_live())

    result = OracleScraper(SLUG).get_details(_job(ats_id=f"JPMC.fa.oraclecloud.com:{LIVE_ID}"))

    assert result.title


@pytest.mark.parametrize(("key", "value"), [("Id", "210000001"), ("Id", None), ("Title", " ")])
def test_a_record_that_does_not_name_the_requisition_is_not_live(httpx_mock, key, value) -> None:
    payload = _live()
    payload["items"][0][key] = value
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=payload)

    with pytest.raises(DetailFetchError, match="does not name it") as caught:
        OracleScraper(SLUG).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.body is not None


def test_a_record_the_parser_cannot_read_is_a_failure(httpx_mock, monkeypatch) -> None:
    httpx_mock.add_response(url=DETAIL.format(id=LIVE_ID), json=_live())

    def broken(self: OracleScraper, item: object, base: str, site: str) -> None:
        raise TypeError("unsupported operand")

    monkeypatch.setattr(OracleScraper, "_parse_job", broken)

    with pytest.raises(DetailFetchError, match="malformed") as caught:
        OracleScraper(SLUG).get_details(_job())

    assert caught.value.status_code == 200


def test_get_description_still_reads_the_shared_detail(httpx_mock) -> None:
    httpx_mock.add_response(url=DESCRIPTION.format(id=LIVE_ID), json=_live())
    httpx_mock.add_response(url=DESCRIPTION.format(id=CLOSED_ID), text=_fixture("closed.json"))
    scraper = OracleScraper(SLUG)
    job = _job()

    text = scraper.get_description(job)

    assert text is not None and text.startswith("**Job Responsibilities**")
    assert job.description is None
    assert scraper.get_description(_job(CLOSED_ID)) is None
