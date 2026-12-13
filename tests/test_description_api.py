from __future__ import annotations

import re
from datetime import datetime

from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import BreezyScraper, SmartRecruitersScraper, WorkableScraper
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry
from ats_scrapers.scrapers.workday import WorkdayScraper

TWO_STEP_PROVIDERS = {
    ATSType.ADP,
    ATSType.AVATURE,
    ATSType.BAMBOOHR,
    ATSType.BREEZY,
    ATSType.BUNDESAGENTUR,
    ATSType.EIGHTFOLD,
    ATSType.EURES,
    ATSType.GEM,
    ATSType.GOOGLE,
    ATSType.HERP,
    ATSType.ICIMS,
    ATSType.JAZZHR,
    ATSType.JOBSCH,
    ATSType.JOIN_COM,
    ATSType.MANFRED,
    ATSType.META,
    ATSType.ORACLE,
    ATSType.PAYCOM,
    ATSType.PERSONIO,
    ATSType.PROGRAMATHOR,
    ATSType.RIPPLING,
    ATSType.SHOPIFY,
    ATSType.SMARTRECRUITERS,
    ATSType.TALEO,
    ATSType.TESLA,
    ATSType.WANTED,
    ATSType.WELLFOUND,
    ATSType.WORKABLE,
    ATSType.WORKDAY,
}


def _job(
    *,
    ats_type: ATSType,
    ats_id: str = "job-1",
    url: str = "https://example.com/jobs/job-1",
    description: str | None = None,
) -> Job:
    return Job(
        url=url,
        title="Engineer",
        company="Acme",
        ats_type=ats_type,
        ats_id=ats_id,
        description=description,
        fetched_at=datetime.now(),
    )


def test_two_step_providers_override_get_description() -> None:
    missing = [
        ats.value
        for ats in sorted(TWO_STEP_PROVIDERS, key=lambda item: item.value)
        if ScraperRegistry.get(ats).get_description is BaseScraper.get_description
    ]

    assert missing == []


def test_workday_overrides_get_details() -> None:
    assert WorkdayScraper.get_details is not BaseScraper.get_details


def test_get_details_overrides_also_define_get_description() -> None:
    """A provider with a native ``get_details`` (own or inherited) must not
    fall back to the base ``get_description``, which only returns
    ``job.description`` and would skip the detail fetch.
    """
    offenders = sorted(
        cls.__name__
        for cls in ScraperRegistry.all().values()
        if cls.get_details is not BaseScraper.get_details
        and cls.get_description is BaseScraper.get_description
    )

    assert offenders == []


def test_base_get_description_returns_existing_description() -> None:
    class DummyScraper(BaseScraper):
        ats = ATSType.CUSTOM

        async def afetch(self) -> list[Job]:
            return []

    job = _job(ats_type=ATSType.CUSTOM, description="Already known.")

    assert DummyScraper("dummy").get_description(job) == "Already known."


def test_base_enrich_descriptions_uses_get_description() -> None:
    class DummyScraper(BaseScraper):
        ats = ATSType.CUSTOM

        async def afetch(self) -> list[Job]:
            return []

        def get_description(self, job: Job) -> str | None:
            return f"Description for {job.ats_id}"

    job = _job(ats_type=ATSType.CUSTOM, description=None)

    DummyScraper("dummy").enrich_descriptions([job])

    assert job.description == "Description for job-1"


def test_workable_get_description_fetches_markdown(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://apply.workable.com/api/v2/accounts/acme/jobs/ABC123", status_code=404
    )
    httpx_mock.add_response(
        url="https://apply.workable.com/acme/jobs/view/ABC123.md",
        text="# Engineer\n\nBuild useful products.",
    )
    job = _job(
        ats_type=ATSType.WORKABLE,
        ats_id="ABC123",
        url="https://apply.workable.com/acme/j/ABC123",
    )

    description = WorkableScraper("acme").get_description(job)

    assert description == "# Engineer\n\nBuild useful products."
    assert job.description is None


def test_workable_markdown_omits_widget_header_and_apply_footer(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://apply.workable.com/api/v2/accounts/acme/jobs/ABC123", status_code=404
    )
    httpx_mock.add_response(
        url="https://apply.workable.com/acme/jobs/view/ABC123.md",
        text=(
            "# Engineer\n\n## Description\nBuild useful products.\n\n"
            "## Apply\n\n[Apply here](https://apply.workable.com/acme/j/ABC123/apply)"
        ),
    )
    job = _job(
        ats_type=ATSType.WORKABLE,
        ats_id="ABC123",
        url="https://apply.workable.com/acme/j/ABC123",
    )

    description = WorkableScraper("acme").get_description(job)

    assert description == "Build useful products."
    assert job.description is None


def test_smartrecruiters_get_description_fetches_detail_api(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://api.smartrecruiters.com/v1/companies/acme/postings/123",
        json={
            "id": "123",
            "name": "Engineer",
            "jobAd": {
                "sections": {
                    "jobDescription": {"text": "<p>Build APIs.</p>"},
                    "qualifications": {"text": "<p>Write tests.</p>"},
                }
            }
        },
    )
    job = _job(
        ats_type=ATSType.SMARTRECRUITERS,
        ats_id="123",
        url="https://jobs.smartrecruiters.com/acme/123",
    )

    description = SmartRecruitersScraper("acme").get_description(job)

    assert description == "Build APIs.\n\nWrite tests."
    assert job.description is None


def test_smartrecruiters_get_description_keeps_every_detail_field(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://api.smartrecruiters.com/v1/companies/acme/postings/123",
        json={
            "id": "123",
            "name": "Engineer",
            "jobAd": {"sections": {"jobDescription": {"text": "<p>Build APIs.</p>"}}},
            "function": {"id": "engineering", "label": "Engineering"},
            "applyUrl": "https://jobs.smartrecruiters.com/acme/123/apply",
        },
    )
    job = _job(
        ats_type=ATSType.SMARTRECRUITERS,
        ats_id="123",
        url="https://jobs.smartrecruiters.com/acme/123",
    )

    SmartRecruitersScraper("acme").get_description(job)

    assert str(job.apply_url) == "https://jobs.smartrecruiters.com/acme/123/apply"
    assert job.job_category is not None


def test_breezy_get_description_fetches_detail_html(httpx_mock) -> None:
    httpx_mock.add_response(
        url=re.compile(r"^https://acme\.breezy\.hr/p/123"),
        text="<html><body><div class='description'>Build hiring tools.</div></body></html>",
    )
    job = _job(
        ats_type=ATSType.BREEZY,
        ats_id="123",
        url="https://acme.breezy.hr/p/123-engineer",
    )

    description = BreezyScraper("acme").get_description(job)

    assert description == "Build hiring tools."
    assert job.description is None


def test_workable_get_description_reads_all_sections_from_json(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://apply.workable.com/api/v2/accounts/acme/jobs/ABC123",
        json={"description": "<p>Build.</p>", "requirements": "Python", "benefits": "Pension"},
    )
    job = _job(ats_type=ATSType.WORKABLE, ats_id="ABC123")
    assert WorkableScraper("acme").get_description(job) == "Build.\n\nPython\n\nPension"
    assert job.description is None
    assert len(httpx_mock.get_requests()) == 1


def test_workable_detail_rate_limit_does_not_trigger_a_second_request(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://apply.workable.com/api/v2/accounts/acme/jobs/ABC123", status_code=429,
    )
    job = _job(ats_type=ATSType.WORKABLE, ats_id="ABC123")
    assert WorkableScraper("acme").get_description(job) is None
    assert len(httpx_mock.get_requests()) == 1
