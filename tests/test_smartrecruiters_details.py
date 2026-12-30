"""Tests for ``SmartRecruitersScraper.get_details``.

Fixtures are real detail answers recorded on 2 Dec 2026, trimmed: a live
posting, a January 2023 posting that now answers ``"active": false``, and
the 400 the API gives for a posting of another company.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import HttpUrl

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import SmartRecruitersScraper
from ats_scrapers.scrapers._details import with_known

FIXTURES = Path(__file__).parent / "fixtures" / "smartrecruiters_details"
API = "https://api.smartrecruiters.com/v1/companies/smartrecruiters/postings"
POSTINGS = "https://jobs.smartrecruiters.com/smartrecruiters"
# The company the recorded 400 was asked under; the posting is SmartRecruiters' own.
OTHER_COMPANY = "no-such-company-zz9"
OTHER_API = f"https://api.smartrecruiters.com/v1/companies/{OTHER_COMPANY}/postings"
LIVE_ID = "744000164793960"
CLOSED_ID = "743999879397763"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def _job(ats_id: str = LIVE_ID, **extra: object) -> Job:
    return Job(
        url=f"{POSTINGS}/{ats_id}",
        title="Engineering Operations Specialist",
        company="smartrecruiters",
        ats_type=ATSType.SMARTRECRUITERS,
        ats_id=ats_id,
        location="Poland",
        fetched_at=datetime(2026, 11, 1, tzinfo=UTC),
        **extra,
    )


def test_live_posting_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", text=_fixture("live_posting.json"))
    job = _job()
    before = job.model_dump()

    read = SmartRecruitersScraper("smartrecruiters").get_details(job)

    assert job.model_dump() == before
    assert read is not job
    assert read.title == "Senior Engineering Operations Specialist (Delivery Coaching)"
    assert read.company == "smartrecruiters"
    assert read.ats_id == LIVE_ID
    assert str(read.url) == f"https://jobs.smartrecruiters.com/smartrecruiters/{LIVE_ID}"
    assert str(read.apply_url).endswith("-delivery-coaching-?oga=true")
    assert read.location == "Poland, Remote, pl"
    assert [(p.label, p.country_iso) for p in read.locations or []] == [
        ("Poland, Remote, Poland", "PL")
    ]
    assert read.workplace_type == "remote"
    assert read.is_remote is True
    assert read.department == "Engineering"
    assert read.team == "Information Technology"
    assert read.job_category is not None
    assert read.employment_type == "FULL_TIME"
    assert read.commitment == "Full-time"
    assert read.requisition_id == "REF2042H"
    assert read.posted_at == datetime(2026, 12, 2, 13, 23, 9, 172000, tzinfo=UTC)
    assert read.description is not None and read.description.startswith("Our Product and Engineering (R&D)")
    assert read.raw is not None and read.raw["experienceLevel"]["id"] == "mid_senior_level"
    assert len(httpx_mock.get_requests()) == 1


def test_fields_the_payload_lacks_keep_the_known_values(httpx_mock) -> None:
    payload = json.loads(_fixture("live_posting.json"))
    del payload["releasedDate"]
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", json=payload)
    posted = datetime(2026, 11, 20, tzinfo=UTC)

    read = SmartRecruitersScraper("smartrecruiters").get_details(_job(posted_at=posted))

    assert read.posted_at == posted


def test_closed_posting_raises_posting_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{API}/{CLOSED_ID}", text=_fixture("closed_posting.json"))
    job = _job(CLOSED_ID)
    before = job.model_dump()

    with pytest.raises(PostingClosedError, match="active: false"):
        SmartRecruitersScraper("smartrecruiters").get_details(job)

    assert job.model_dump() == before


def test_posting_of_another_company_is_a_400_with_its_code(httpx_mock) -> None:
    body = _fixture("wrong_company.json")
    httpx_mock.add_response(url=f"{OTHER_API}/{LIVE_ID}", status_code=400, text=body)

    with pytest.raises(DetailFetchError) as excinfo:
        SmartRecruitersScraper(OTHER_COMPANY).get_details(_job())

    assert excinfo.value.status_code == 400
    assert excinfo.value.error_code == "ILLEGAL_ARGUMENT"
    assert excinfo.value.body == body
    assert "400 ILLEGAL_ARGUMENT" in str(excinfo.value)


@pytest.mark.parametrize("status", [404, 429, 503])
def test_failure_carries_status_and_body_without_retry(httpx_mock, status: int) -> None:
    # Synthesized: these statuses could not be recorded.
    body = json.dumps({"httpCode": status, "code": "ERROR", "message": "synthetic"})
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", status_code=status, text=body)

    with pytest.raises(DetailFetchError) as excinfo:
        SmartRecruitersScraper("smartrecruiters").get_details(_job())

    assert excinfo.value.status_code == status
    assert excinfo.value.body == body
    assert excinfo.value.error_code == "ERROR"
    assert len(httpx_mock.get_requests()) == 1


def test_transport_error_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError("connection refused"))

    with pytest.raises(DetailFetchError) as excinfo:
        SmartRecruitersScraper("smartrecruiters").get_details(_job())

    assert excinfo.value.status_code is None
    assert excinfo.value.__cause__ is not None
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("body", ["<html>maintenance</html>", "[]", '{"jobAd": {}}'])
def test_200_that_is_not_a_posting_is_a_failed_read(httpx_mock, body: str) -> None:
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", text=body)

    with pytest.raises(DetailFetchError) as excinfo:
        SmartRecruitersScraper("smartrecruiters").get_details(_job())

    assert excinfo.value.status_code == 200


def test_get_details_needs_an_ats_id(httpx_mock) -> None:
    job = _job().model_copy(update={"ats_id": None})

    with pytest.raises(DetailFetchError) as excinfo:
        SmartRecruitersScraper("smartrecruiters").get_details(job)

    assert excinfo.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_reads_the_same_payload(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", text=_fixture("live_posting.json"))
    job = _job()

    description = SmartRecruitersScraper("smartrecruiters").get_description(job)

    assert description is not None and description.startswith("Our Product and Engineering (R&D)")
    assert job.description is None
    assert job.workplace_type == "remote"


def test_get_description_of_a_closed_posting_is_none(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{API}/{CLOSED_ID}", text=_fixture("closed_posting.json"))
    job = _job(CLOSED_ID, raw={"replacement_url": f"{POSTINGS}/123"})

    assert SmartRecruitersScraper("smartrecruiters").get_description(job) is None
    assert job.raw is None


def test_get_description_returns_none_on_failure(httpx_mock) -> None:
    httpx_mock.add_response(
        url=f"{OTHER_API}/{LIVE_ID}", status_code=400, text=_fixture("wrong_company.json")
    )

    assert SmartRecruitersScraper(OTHER_COMPANY).get_description(_job()) is None


def test_a_moved_posting_does_not_keep_the_old_places_fields() -> None:
    def job(location: str, **fields: Any) -> Job:
        return Job(
            url="https://jobs.smartrecruiters.com/Acme/1",
            title="Engineer",
            company="Acme",
            ats_type=ATSType.SMARTRECRUITERS,
            ats_id="1",
            location=location,
            **fields,
        )

    known = job(
        "Paris, France",
        country_iso="FR",
        lat=48.85,
        lon=2.35,
        workplace_type="remote",
        is_remote=True,
        uuid="0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b",
    )

    moved = with_known(job("Berlin, Germany"), known)
    stayed = with_known(job("Paris, France"), known)

    assert (moved.country_iso, moved.lat, moved.uuid) == (None, None, known.uuid)
    assert (moved.workplace_type, moved.is_remote) == (None, None)
    assert (stayed.country_iso, stayed.lat) == ("FR", 48.85)
    assert (stayed.workplace_type, stayed.is_remote) == ("remote", True)


@pytest.mark.parametrize("change", [{"id": "744000000000000"}, {"id": None}, {"name": " "}])
def test_a_posting_that_does_not_name_the_job_is_not_live(httpx_mock, change) -> None:
    payload = {**json.loads(_fixture("live_posting.json")), **change}
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", json=payload)

    with pytest.raises(DetailFetchError, match="does not name") as excinfo:
        SmartRecruitersScraper("smartrecruiters").get_details(_job())

    assert excinfo.value.status_code == 200
    assert excinfo.value.body is not None


def test_a_posting_the_parser_cannot_read_is_a_failure(httpx_mock, monkeypatch) -> None:
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", json=json.loads(_fixture("live_posting.json")))

    def broken(self: SmartRecruitersScraper, item: object) -> None:
        raise AttributeError("'str' object has no attribute 'get'")

    monkeypatch.setattr(SmartRecruitersScraper, "_parse_job", broken)

    with pytest.raises(DetailFetchError, match="malformed") as excinfo:
        SmartRecruitersScraper("smartrecruiters").get_details(_job())

    assert excinfo.value.status_code == 200


def test_a_new_attendance_does_not_keep_the_old_remote_flag() -> None:
    def job(**fields: Any) -> Job:
        return Job(
            url="https://jobs.smartrecruiters.com/Acme/1",
            title="Engineer",
            company="Acme",
            ats_type=ATSType.SMARTRECRUITERS,
            ats_id="1",
            location="Paris, France",
            **fields,
        )

    known = job(workplace_type="remote", is_remote=True)

    hybrid = with_known(job(workplace_type="hybrid"), known)
    silent = with_known(job(), known)

    assert (hybrid.workplace_type, hybrid.is_remote) == ("hybrid", None)
    assert (silent.workplace_type, silent.is_remote) == ("remote", True)


def test_a_new_pay_does_not_keep_the_old_figures() -> None:
    def job(**fields: Any) -> Job:
        return Job(
            url="https://jobs.smartrecruiters.com/Acme/1",
            title="Engineer",
            company="Acme",
            ats_type=ATSType.SMARTRECRUITERS,
            ats_id="1",
            **fields,
        )

    known = job(salary_summary="$100K - $120K", salary_min=100_000.0, salary_max=120_000.0, salary_currency="USD")

    changed = with_known(job(salary_summary="$130K - $150K"), known)
    same = with_known(job(salary_summary="$100K - $120K"), known)
    silent = with_known(job(), known)

    assert (changed.salary_summary, changed.salary_min, changed.salary_max) == ("$130K - $150K", None, None)
    assert (same.salary_min, same.salary_max, same.salary_currency) == (100_000.0, 120_000.0, "USD")
    assert (silent.salary_min, silent.salary_max, silent.salary_currency) == (100_000.0, 120_000.0, "USD")


def test_a_not_modified_answer_keeps_its_status_and_body(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", status_code=304, text="not modified")

    with pytest.raises(DetailFetchError) as excinfo:
        SmartRecruitersScraper("smartrecruiters").get_details(_job())

    assert excinfo.value.status_code == 304
    assert excinfo.value.body == "not modified"


@pytest.mark.parametrize("change", [{"id": "744000000000000"}, {"name": ""}])
def test_an_inactive_answer_that_does_not_name_the_job_is_not_closed(httpx_mock, change) -> None:
    payload = {**json.loads(_fixture("live_posting.json")), "active": False, **change}
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", json=payload)

    with pytest.raises(DetailFetchError, match="does not name") as excinfo:
        SmartRecruitersScraper("smartrecruiters").get_details(_job())

    assert not isinstance(excinfo.value, PostingClosedError)
    assert excinfo.value.status_code == 200
    assert excinfo.value.body is not None


@pytest.mark.parametrize("target, valid", [
    (f"https://jobs.smartrecruiters.com/SmartRecruiters/{LIVE_ID}-engineer", True),
    (f"https://jobs.smartrecruiters.com/smartrecruiters/{LIVE_ID}/", True),
    (f"https://jobs.smartrecruiters.com/smartrecruiters/{CLOSED_ID}-former-title", False),
    (f"https://jobs.smartrecruiters.com/other/{LIVE_ID}", False),
    (f"https://jobs.smartrecruiters.com/smartrecruiters/{LIVE_ID}/apply", False),
    (f"https://example.org/smartrecruiters/{LIVE_ID}", False),
    ("https://jobs.smartrecruiters.com/smartrecruiters/abc", False),
    (None, False),
    ([], False),
])
def test_closed_posting_keeps_only_a_distinct_same_board_target(httpx_mock, target, valid) -> None:
    payload = {**json.loads(_fixture("closed_posting.json")), "postingUrl": target}
    httpx_mock.add_response(url=f"{API}/{CLOSED_ID}", json=payload)
    with pytest.raises(PostingClosedError, match="active: false") as caught:
        SmartRecruitersScraper("smartrecruiters").get_details(_job(CLOSED_ID))
    expected = f"https://jobs.smartrecruiters.com/smartrecruiters/{LIVE_ID}" if valid else None
    assert caught.value.replacement_url == expected
    assert len(httpx_mock.get_requests()) == 1


def _live_posting_pointing_to(posting_id: str) -> dict[str, Any]:
    payload = json.loads(_fixture("live_posting.json"))
    payload["postingUrl"] = payload["postingUrl"].replace(LIVE_ID, posting_id)
    return payload


def test_fetch_keeps_the_replacement_on_the_listed_posting(httpx_mock) -> None:
    payload = _live_posting_pointing_to(CLOSED_ID)
    listing = {key: payload[key] for key in ("id", "name", "company")}
    httpx_mock.add_response(url=f"{API}?limit=100&offset=0", json={"content": [listing]})
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", json=payload)

    (job,) = SmartRecruitersScraper("smartrecruiters").fetch()

    assert job.ats_id == LIVE_ID
    assert str(job.url) == f"{POSTINGS}/{LIVE_ID}"
    assert job.description
    assert job.raw == {"company": listing["company"], "replacement_url": f"{POSTINGS}/{CLOSED_ID}"}
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize("new_id", [CLOSED_ID, LIVE_ID])
def test_get_description_refreshes_the_replacement(httpx_mock, new_id) -> None:
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", json=_live_posting_pointing_to(new_id))
    job = _job(raw={"replacement_url": f"{POSTINGS}/123", "other": True})

    assert SmartRecruitersScraper("smartrecruiters").get_description(job)

    assert job.ats_id == LIVE_ID
    assert str(job.url) == f"{POSTINGS}/{LIVE_ID}"
    assert job.raw is not None and job.raw["other"] is True
    assert job.raw.get("replacement_url") == (f"{POSTINGS}/{new_id}" if new_id != LIVE_ID else None)
    assert len(httpx_mock.get_requests()) == 1


def test_get_details_preserves_the_slugged_posting_url(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", json=_live_posting_pointing_to(CLOSED_ID))
    original = HttpUrl(f"{POSTINGS}/{LIVE_ID}-engineer")
    job = _job()
    job.url = original

    read = SmartRecruitersScraper("smartrecruiters").get_details(job)

    assert read.ats_id == LIVE_ID
    assert read.url == job.url == original
    assert read.raw is not None and read.raw["replacement_url"] == f"{POSTINGS}/{CLOSED_ID}"


@pytest.mark.parametrize("new_id", [CLOSED_ID, LIVE_ID])
def test_readable_posting_can_point_to_another_id_without_changing_status(httpx_mock, new_id) -> None:
    payload = _live_posting_pointing_to(new_id)
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", json=payload)
    job = _job(raw={"replacement_url": f"{POSTINGS}/123", "other": True, "company": {"name": "Old"}})
    before = job.model_dump()
    read = SmartRecruitersScraper("smartrecruiters").get_details(job)
    assert read.ats_id == LIVE_ID
    assert read.url == job.url
    assert read.raw is not None and read.raw["other"] is True
    assert read.raw["company"] == payload["company"]
    assert read.raw.get("replacement_url") == (f"{POSTINGS}/{new_id}" if new_id != LIVE_ID else None)
    assert job.model_dump() == before
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(("compensation", "salary"), [
    ({"min": 125000, "max": 155000, "currency": "USD", "period": "YEARLY"}, (125000, 155000, "USD", "YEAR")),
    ({"max": 36404, "currency": "GBP", "period": "YEARLY"}, (None, 36404, "GBP", "YEAR")),
    ({"min": 14.5, "currency": "EUR", "period": "HOURLY"}, (14.5, None, "EUR", "HOUR")),
    ({"min": 2000, "max": 2500, "currency": "EUR", "period": "FORTNIGHTLY"}, (2000, 2500, "EUR", None)),
    ({"min": 0, "max": 0, "currency": "EUR", "period": "YEARLY"}, (None, None, None, None)),
    ({"min": 50, "max": 20, "currency": "EUR", "period": "HOURLY"}, (None, None, None, None)),
    ({"min": 20, "max": 50, "period": "HOURLY"}, (None, None, None, None)),
    ("20-50", (None, None, None, None)),
])
def test_the_pay_a_posting_states(httpx_mock, compensation, salary) -> None:
    payload = {**json.loads(_fixture("live_posting.json")), "compensation": compensation}
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", json=payload, is_reusable=True)
    scraper = SmartRecruitersScraper("smartrecruiters")
    described = _job()

    read = scraper.get_details(_job())
    scraper.get_description(described)

    for job in (read, described):
        assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period) == salary


def test_the_pay_a_posting_states_replaces_the_known_one_whole(httpx_mock) -> None:
    payload = {**json.loads(_fixture("live_posting.json")),
               "compensation": {"max": 36404, "currency": "GBP", "period": "FORTNIGHTLY"}}
    httpx_mock.add_response(url=f"{API}/{LIVE_ID}", json=payload)
    known = _job().model_copy(update={"salary_min": 125000.0, "salary_max": 155000.0, "salary_currency": "USD",
                                      "salary_period": "YEAR", "salary_summary": "$125K to $155K"})

    job = SmartRecruitersScraper("smartrecruiters").get_details(known)

    assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period, job.salary_summary) == (
        None, 36404, "GBP", None, None)
