"""Tests for the Darwinbox multi-tenant scraper."""

from __future__ import annotations

import json
import sys
import types
from datetime import UTC
from typing import Any

import pytest

import ats_scrapers.scrapers.darwinbox as darwinbox_module
from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import DarwinboxScraper, ScraperRegistry

API = "https://airtel.darwinbox.in/ms/candidateapi/job/alljobs"


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self.status_code = status_code
        self.text = json.dumps(payload)
        self.headers: dict[str, str] = {}


@pytest.fixture
def fake_httpcloak(monkeypatch):
    responses: list[FakeResponse] = []
    calls: list[dict[str, Any]] = []
    module = types.ModuleType("httpcloak")

    def post(url: str, **kwargs: Any) -> FakeResponse:
        calls.append({"url": url, **kwargs})
        if not responses:
            raise AssertionError("unexpected httpcloak POST")
        return responses.pop(0)

    def get(url: str, **kwargs: Any) -> FakeResponse:
        calls.append({"url": url, "method": "GET", **kwargs})
        if not responses:
            raise AssertionError("unexpected httpcloak GET")
        return responses.pop(0)

    module.post = post  # type: ignore[attr-defined]
    module.get = get  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "httpcloak", module)
    return responses, calls


def listing(job_id: str = "a123", title: str = "Solution Architect") -> dict:
    return {
        "_id": "mongo-id",
        "id": job_id,
        "designation": "designation-id",
        "designation_display_name": title,
        "internal_job_code": "Job_123",
        "employee_type": "employee-type-id",
        "experience_from": "3",
        "experience_to": "7",
        "jd": "&lt;p&gt;Build reliable platforms.&lt;/p&gt;",
        "country": "India",
        "created_on": "2026-05-08T05:06:48.000Z",
        "posted_on": 1778178600,
        "is_remote": 1,
        "department_name": "Enterprise Sales",
        "emp_type_name": "Employee",
        "functional_area_name": "Airtel Core",
        "tool_tip_locations": [
            "Bangalore, Karnataka, India",
            "Mumbai, Maharashtra, India",
        ],
        "job_tags": ["priority"],
    }


def payload(items: list[dict], total: int | None = None) -> dict:
    return {
        "status": "success",
        "data": items,
        "job_counts": len(items) if total is None else total,
    }


def test_registry_resolves_darwinbox() -> None:
    assert ScraperRegistry.get(ATSType.DARWINBOX) is DarwinboxScraper
    assert DarwinboxScraper.fetch_engine == "cloak"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("airtel", ("airtel", "in")),
        ("pwc.com", ("pwc", "com")),
        ("bigbasket.in", ("bigbasket", "in")),
        (
            "https://sbchero.darwinbox.com/ms/candidate/careers",
            ("sbchero", "com"),
        ),
    ],
)
def test_resolves_supported_tenant_forms(value: str, expected: tuple[str, str]) -> None:
    assert DarwinboxScraper(value)._resolve_tenant() == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "bad slug",
        "bad_slug",
        f"{'a' * 64}.in",
        "trailing-.com",
        "https://example.com/careers",
    ],
)
def test_rejects_invalid_tenant(value: str) -> None:
    with pytest.raises(ScraperError):
        DarwinboxScraper(value)._resolve_tenant()


def test_parses_current_alljobs_payload(fake_httpcloak) -> None:
    responses, calls = fake_httpcloak
    responses.append(FakeResponse(payload([listing()])))

    [result] = DarwinboxScraper("airtel").fetch()

    assert result.ats_type is ATSType.DARWINBOX
    assert result.ats_id == "a123"
    assert result.global_id == "darwinbox:a123"
    assert result.title == "Solution Architect"
    assert result.company == "airtel"
    assert result.location == (
        "Bangalore, Karnataka, India; Mumbai, Maharashtra, India"
    )
    assert result.country_iso == "IN"
    assert result.region == "Asia"
    assert result.is_remote is True
    assert result.department == "Enterprise Sales"
    assert result.team == "Airtel Core"
    assert result.requisition_id == "Job_123"
    assert result.employment_type == "FULL_TIME"
    assert result.commitment == "Employee"
    assert result.experience == 3
    assert result.description == "Build reliable platforms."
    assert result.posted_at is not None
    assert str(result.url) == "https://airtel.darwinbox.in/ms/candidate/careers/a123"
    assert calls[0]["url"] == API
    assert calls[0]["params"] == {"companyId": "main"}
    assert calls[0]["json"]["page"] == 1
    assert calls[0]["timeout"] == 30


def test_uses_catalog_company_name(fake_httpcloak) -> None:
    responses, _calls = fake_httpcloak
    responses.append(FakeResponse(payload([listing()])))

    [result] = DarwinboxScraper("airtel", company_name="Airtel").fetch()

    assert result.company == "Airtel"


def test_com_tenant_uses_com_host(fake_httpcloak) -> None:
    responses, calls = fake_httpcloak
    responses.append(FakeResponse(payload([])))
    assert DarwinboxScraper("pwc.com").fetch() == []
    assert calls[0]["url"].startswith("https://pwc.darwinbox.com/")


def test_paginates_and_deduplicates(fake_httpcloak) -> None:
    responses, calls = fake_httpcloak
    first = [listing(f"id-{index}", f"Job {index}") for index in range(10)]
    second = [listing("id-9", "Job 9"), listing("id-10", "Job 10")]
    responses.extend(
        [
            FakeResponse(payload(first, total=11)),
            FakeResponse(payload(second, total=11)),
        ]
    )

    jobs = DarwinboxScraper("airtel").fetch()

    assert len(jobs) == 11
    assert [call["json"]["page"] for call in calls] == [1, 2]


def test_raises_instead_of_silently_truncating_at_page_cap(fake_httpcloak, monkeypatch) -> None:
    responses, _calls = fake_httpcloak
    monkeypatch.setattr(darwinbox_module, "MAX_PAGES", 1)
    responses.append(
        FakeResponse(
            payload(
                [listing(f"id-{index}", f"Job {index}") for index in range(10)],
                total=20,
            )
        )
    )

    with pytest.raises(ScraperError, match="reached the safety cap"):
        DarwinboxScraper("airtel").fetch()


def test_preserves_zero_experience_and_normalizes_country_and_naive_time(
    fake_httpcloak,
) -> None:
    responses, _calls = fake_httpcloak
    item = listing()
    item.update(
        {
            "country": "Thailand",
            "experience_from": 0,
            "experience_from_num": 4,
            "posted_on": None,
            "created_on": "2026-05-08T05:06:48",
        }
    )
    responses.append(FakeResponse(payload([item])))

    [result] = DarwinboxScraper("airtel").fetch()

    assert result.country_iso == "TH"
    assert result.region == "Asia"
    assert result.experience == 0
    assert result.posted_at is not None
    assert result.posted_at.tzinfo is UTC


@pytest.mark.parametrize(
    ("country", "country_iso", "region"),
    [
        ("Canada", "CA", "North America"),
        ("United Kingdom", "GB", "Europe"),
        ("United States", "US", "North America"),
    ],
)
def test_normalizes_global_countries(
    fake_httpcloak,
    country: str,
    country_iso: str,
    region: str,
) -> None:
    responses, _calls = fake_httpcloak
    item = listing()
    item["country"] = country
    responses.append(FakeResponse(payload([item])))

    [result] = DarwinboxScraper("airtel").fetch()

    assert result.country_iso == country_iso
    assert result.region == region


def test_skips_rows_missing_identity(fake_httpcloak) -> None:
    responses, _calls = fake_httpcloak
    responses.append(
        FakeResponse(payload([listing(job_id=""), listing(title="")]))
    )
    assert DarwinboxScraper("airtel").fetch() == []


def test_api_failure_envelope_raises(fake_httpcloak) -> None:
    responses, _calls = fake_httpcloak
    responses.append(FakeResponse({"status": "failure", "message": "boom"}))
    with pytest.raises(ScraperError, match="API failure"):
        DarwinboxScraper("airtel").fetch()


def test_non_object_payload_raises(fake_httpcloak) -> None:
    responses, _calls = fake_httpcloak
    responses.append(FakeResponse([]))
    with pytest.raises(ScraperError, match="non-object"):
        DarwinboxScraper("airtel").fetch()


def test_unknown_tenant_is_not_found(fake_httpcloak) -> None:
    responses, calls = fake_httpcloak
    responses.append(
        FakeResponse(
            {
                "status": "error",
                "data": {"message": "Internal Server Error - Invalid subdomain: airtel"},
            },
            status_code=500,
        )
    )
    with pytest.raises(CompanyNotFoundError, match="invalid subdomain"):
        DarwinboxScraper("airtel").fetch()
    assert len(calls) == 1


def test_other_500_is_retried(fake_httpcloak) -> None:
    responses, calls = fake_httpcloak
    responses.append(FakeResponse({"status": "error"}, status_code=500))
    responses.append(FakeResponse(payload([listing()])))
    assert len(DarwinboxScraper("airtel").fetch()) == 1
    assert len(calls) == 2


def test_fixed_term_in_employee_type():
    job = DarwinboxScraper("acme")._parse_listing({**listing(), "emp_type_name": "Fixed term"},
                                                  "acme", "in", "https://acme.darwinbox.in")
    assert job.engagement_type == "fixed_term" and job.commitment == "Fixed term"


# --- descriptions from the job page --------------------------------------------

PWC_JOB_ID = "a6b09afc84f9c5"
PWC_DETAIL = f"https://pwc.darwinbox.com/ms/candidateapi/job/{PWC_JOB_ID}"

# A listing row and its job page data as pwc.darwinbox.com serves them
# (trimmed): the listing carries no ``jd``, only an empty ``jd_summary``.
PWC_ROW = {
    "_id": "6b09afc823682afe840d12c4",
    "id": PWC_JOB_ID,
    "designation_display_name": "IN_Associate_Project Managemnt_IGT Social_Advisory_Gurgaon",
    "internal_job_code": "Job8450",
    "experience_from": "5",
    "experience": "5 - 6 Years",
    "officelocation_show_arr_list": ["Gurugram 10 C, Gurugram, Haryana, India"],
    "country": "India",
    "created_on": "2026-11-27T16:28:56.000Z",
    "is_remote": 0,
    "department_name": "One Consulting",
    "emp_type_name": "Fixed Term",
    "jd_summary": "",
    "posted_on": 1795804200,
    "tool_tip_locations": ["Gurugram 10 C, Gurugram, Haryana, India"],
}
PWC_POSTING = {
    "status": "success",
    "message": {
        "job": [{
            "id": PWC_JOB_ID,
            "designation_display_name": PWC_ROW["designation_display_name"],
            "jd": (
                "&lt;p class=&quot;MsoNormal&quot;&gt;&lt;b&gt;&lt;span style=&quot;"
                "font-size:10pt;line-height:115%;&quot;&gt;Job\nProfile:&lt;/span&gt;"
                "&lt;/b&gt;&lt;span style=&quot;font-size:10pt;line-height:115%;&quot;"
                "&gt; At PwC, our\npeople in sustainability focus on integrating "
                "environmental, social, economic,\nand governance considerations into "
                "business strategies and operations.&lt;/span&gt;&lt;/p&gt;"
            ),
            "experience": "5 - 6 Years",
            "timezone": "Asia/Kolkata",
        }],
        "isSaved": False,
    },
}
PWC_TEXT = (
    "Job Profile: At PwC, our people in sustainability focus on integrating "
    "environmental, social, economic, and governance considerations into business "
    "strategies and operations."
)


def test_a_listing_without_text_takes_its_job_page(fake_httpcloak) -> None:
    responses, calls = fake_httpcloak
    responses.append(FakeResponse(payload([PWC_ROW])))
    responses.append(FakeResponse(PWC_POSTING))

    [result] = DarwinboxScraper("pwc.com").fetch()

    assert result.description == PWC_TEXT
    assert calls[1]["method"] == "GET"
    assert calls[1]["url"] == PWC_DETAIL


def test_get_description_reads_the_job_page(fake_httpcloak) -> None:
    responses, calls = fake_httpcloak
    responses.append(FakeResponse(payload([PWC_ROW])))
    scraper = DarwinboxScraper("pwc.com", include_descriptions=False)
    [result] = scraper.fetch()
    assert result.description is None

    responses.append(FakeResponse(PWC_POSTING))

    assert scraper.get_description(result) == PWC_TEXT
    assert calls[-1]["url"] == PWC_DETAIL


def test_a_job_page_that_cannot_be_read_leaves_the_listing(fake_httpcloak) -> None:
    responses, _calls = fake_httpcloak
    responses.append(FakeResponse(payload([PWC_ROW])))
    responses.append(FakeResponse({"status": "failure", "message": "Job not found"}, 422))

    [result] = DarwinboxScraper("pwc.com").fetch()

    assert result.description is None
    assert result.title == PWC_ROW["designation_display_name"]


def test_the_template_placeholder_is_no_description(fake_httpcloak) -> None:
    responses, _calls = fake_httpcloak
    row = {**listing(), "jd": "Please enter job description"}
    responses.append(FakeResponse(payload([row])))
    responses.append(FakeResponse({
        "status": "success",
        "message": {"job": [{"id": row["id"], "jd": "Please enter job description"}]},
    }))

    [result] = DarwinboxScraper("airtel").fetch()

    assert result.description is None


# --- portals other than main -------------------------------------------------

PORTAL = "a61cb038c35a54"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("airtel", ("airtel", "in", "main")),
        (f"ashokleyland/{PORTAL}", ("ashokleyland", "in", PORTAL)),
        ("jgsummit.com/60865805f1d11", ("jgsummit", "com", "60865805f1d11")),
        (
            f"https://ashokleyland.darwinbox.in/ms/candidatev2/{PORTAL}/careers/allJobs",
            ("ashokleyland", "in", PORTAL),
        ),
        (
            "https://tclmywow.darwinbox.com/ms/candidatev2/main/careers/home",
            ("tclmywow", "com", "main"),
        ),
    ],
)
def test_resolves_the_portal_a_board_names(
    value: str, expected: tuple[str, str, str]
) -> None:
    assert DarwinboxScraper(value)._resolve_board() == expected


@pytest.mark.parametrize("value", ["airtel/bad portal", "airtel/a_b"])
def test_rejects_a_malformed_portal(value: str) -> None:
    with pytest.raises(ScraperError):
        DarwinboxScraper(value)._resolve_board()


def test_a_portal_board_lists_and_links_its_own_portal(fake_httpcloak) -> None:
    responses, calls = fake_httpcloak
    responses.append(FakeResponse(payload([listing("a6b20e834d8218")])))
    responses.append(FakeResponse({
        "status": "success",
        "message": {"job": [{"id": "a6b20e834d8218", "jd": "<p>Run the line.</p>"}]},
    }))

    [result] = DarwinboxScraper(
        f"ashokleyland/{PORTAL}", company_name="Ashok Leyland"
    ).fetch()

    assert calls[0]["url"] == "https://ashokleyland.darwinbox.in/ms/candidateapi/job/alljobs"
    assert calls[0]["params"] == {"companyId": PORTAL}
    assert calls[0]["json"]["companyId"] == PORTAL
    assert str(result.url) == (
        f"https://ashokleyland.darwinbox.in/ms/candidatev2/{PORTAL}"
        "/careers/jobDetails/a6b20e834d8218"
    )
    assert result.company == "Ashok Leyland"
    assert result.raw["portal"] == PORTAL


def test_a_portal_job_page_is_read_with_its_portal(fake_httpcloak) -> None:
    responses, calls = fake_httpcloak
    row = {**listing("a6b20e834d8218"), "jd": ""}
    responses.append(FakeResponse(payload([row])))
    responses.append(FakeResponse({
        "status": "success",
        "message": {"job": [{"id": "a6b20e834d8218", "jd": "<p>Run the line.</p>"}]},
    }))

    [result] = DarwinboxScraper(f"ashokleyland/{PORTAL}").fetch()

    assert result.description == "Run the line."
    assert calls[1]["url"] == (
        "https://ashokleyland.darwinbox.in/ms/candidateapi/job/a6b20e834d8218"
    )
    assert calls[1]["params"] == {"companyId": PORTAL}
