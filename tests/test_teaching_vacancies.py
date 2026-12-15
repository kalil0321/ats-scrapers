from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import TeachingVacanciesScraper
from ats_scrapers.scrapers import teaching_vacancies as module
from ats_scrapers.scrapers.base import ScraperRegistry
from tests._fake_site import FakeSite, read


def test_registry_has_teaching_vacancies() -> None:
    assert ScraperRegistry.get(ATSType.TEACHING_VACANCIES) is TeachingVacanciesScraper


def _posting(slug: str, **changes: object) -> dict[str, Any]:
    return {
        "title": "Teacher of  English",
        "jobBenefits": "<p>Cycle scheme</p>",
        "datePosted": "2026-12-15",
        "description": "<p>Join <b>us</b>.</p><p>Apply now.</p>",
        "occupationalCategory": "teaching_assistant",
        "employmentType": ["PART_TIME"],
        "validThrough": "2027-01-03T23:59:00+00:00",
        "url": f"https://teaching-vacancies.service.gov.uk/jobs/{slug}",
        "baseSalary": {"currency": "GBP", "value": {"value": "£18,634.00\n\r Annually (Actual)", "unitText": "YEAR"}},
        "jobLocation": {"address": {"addressLocality": "Leeds", "addressRegion": "Yorkshire", "postalCode": "LS1"}},
        "hiringOrganization": {"name": "Hill School", "sameAs": "http://hill.sch.uk", "identifier": "137134"},
        **changes,
    }


def _schools(pages: list[list[str]], listed: list[str], gone: frozenset[str] = frozenset()) -> FakeSite:
    def answer(path: str, query: dict[str, str]) -> object:
        if path == "/sitemap.xml":
            entries = "".join(f"<url><loc>https://teaching-vacancies.service.gov.uk/jobs/{slug}</loc></url>"
                              for slug in listed)
            return f"<urlset><url><loc>https://teaching-vacancies.service.gov.uk/teaching-jobs</loc></url>{entries}</urlset>"
        if path == "/api/v1/jobs.json":
            return {"data": [_posting(slug) for slug in pages[int(query["page"]) - 1]],
                    "meta": {"totalPages": len(pages)}}
        slug = path.removeprefix("/api/v1/jobs/").removesuffix(".json")
        return None if slug in gone else _posting(slug)

    return FakeSite(answer)


def test_teaching_vacancies_reads_by_name_what_its_pages_left_out() -> None:
    site = _schools([["a", "b"], ["b", "c"]], ["a", "b", "c", "d"])
    assert {job.ats_id for job in read(TeachingVacanciesScraper(), site)} == {"a", "b", "c", "d"}
    assert [path for path, _ in site.requests if path.startswith("/api/v1/jobs/")] == ["/api/v1/jobs/d.json"]


def test_teaching_vacancies_fails_when_listed_postings_are_missing() -> None:
    with pytest.raises(ScraperError, match="read 1 of 3"):
        read(TeachingVacanciesScraper(),
              _schools([["a"]], ["a", "b", "c"], gone=frozenset({"b", "c"})))


def test_teaching_vacancies_fails_without_its_sitemap_entries() -> None:
    with pytest.raises(ScraperError, match="read 0 of 0"):
        read(TeachingVacanciesScraper(), _schools([["a"]], []))


def test_teaching_vacancies_fields() -> None:
    job = module._parse(_posting("english-hill-school"))
    assert job is not None
    assert (job.global_id, job.title, job.company) == (
        "teaching_vacancies:english-hill-school", "Teacher of English", "Hill School")
    assert (job.country_iso, job.location) == ("GB", "Leeds, Yorkshire, United Kingdom")
    assert (job.salary_summary, job.salary_currency, job.salary_min) == ("£18,634.00 Annually (Actual)", "GBP", None)
    assert (job.employment_type, job.job_category) == ("PART_TIME", "teaching assistant")
    assert job.description is not None and "<" not in job.description and "Apply now." in job.description
    assert job.application_deadline == datetime(2027, 1, 3, 23, 59, tzinfo=UTC)


@pytest.mark.parametrize(("labels", "expected"), [
    (["FULL_TIME"], "FULL_TIME"), (["FULL_TIME", "PART_TIME"], None),
    (["PART_TIME", "TEMPORARY"], "TEMPORARY"), ([], None),
])
def test_teaching_vacancies_employment(labels: list[str], expected: str | None) -> None:
    assert module._employment(labels) == expected
