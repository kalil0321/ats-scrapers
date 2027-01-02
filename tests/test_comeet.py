from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, JobLocation
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import ComeetScraper
from ats_scrapers.scrapers.base import ScraperRegistry

PAGE = "https://www.comeet.com/jobs/enlightenergy/99.006"


def _position(uid: str = "C2.673", name: str = "Asset Manager", **fields: object) -> dict[str, object]:
    position: dict[str, object] = {
        "name": name,
        "department": "Asset Management",
        "location": {
            "name": "Sweden", "country": "SE", "city": None, "state": None, "is_remote": True,
        },
        "url_comeet_hosted_page": f"{PAGE}/asset-manager/{uid}",
        "url_active_page": f"{PAGE}/asset-manager/{uid}",
        "employment_type": "Full-time",
        "experience_level": None,
        "uid": uid,
        "time_updated": "2026-12-14T09:40:55Z",
        "company_name": "Enlight",
        "is_internal": False,
        "workplace_type": "Remote",
        "custom_fields": {"details": [
            {"name": "Requirements", "value": "<ul><li>Five years in asset management</li></ul>", "order": 2},
            {"name": "Description", "value": "<p>Run our <strong>wind farms</strong>.</p>", "order": 1},
        ]},
    }
    position.update(fields)
    return position


def _page(*positions: dict[str, object], company: dict[str, object] | None = None) -> str:
    data = company if company is not None else {
        "name": "Enlight", "website": "www.enlightenergy.co.il", "company_uid": "99.006", "slug": "enlightenergy",
    }
    return (
        "<html><head><script>\n"
        f"COMPANY_DATA = {json.dumps(data)};\n"
        f"COMPANY_POSITIONS_DATA = {json.dumps(list(positions))};\n"
        "</script></head><body></body></html>"
    )


def test_registry_and_addresses_resolve_comeet() -> None:
    assert ScraperRegistry.get(ATSType.COMEET) is ComeetScraper
    resolved = resolve_careers_url(PAGE)
    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.COMEET, "enlightenergy/99.006")
    resolved = resolve_careers_url("https://www.comeet.co/jobs/EconergyTech/88.00d/technical-asset-manager/0D.F64")
    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.COMEET, "econergytech/88.00D")
    resolved = resolve_careers_url("https://www.comeet.com/jobs/geoedge.com/82.00A")
    assert resolved is not None
    assert resolved.slug == ComeetScraper(resolved.slug).company_slug == "geoedge.com/82.00A"
    for url in ("https://www.comeet.com/", "https://www.comeet.com/jobs/acme", "https://www.comeet.com/resources/x"):
        assert resolve_careers_url(url) is None


@pytest.mark.parametrize(
    "slug",
    ["enlightenergy/99.006", " EnlightEnergy/99.006 ", PAGE, f"{PAGE}/asset-manager/C2.673", "www.comeet.co/jobs/enlightenergy/99.006"],
)
def test_reads_the_company_and_uid_from_a_slug(slug: str) -> None:
    scraper = ComeetScraper(slug)
    assert scraper.company_slug == "enlightenergy/99.006"
    assert scraper.page_url == PAGE


@pytest.mark.parametrize(
    "slug",
    ["", "enlightenergy", "enlightenergy/99", "enlight energy/99.006", "https://evil.com/jobs/a/99.006",
     "https://www.comeet.com/careers/a/99.006", "https://www.comeet.com/jobs/a"],
)
def test_rejects_a_slug_that_names_no_company(slug: str) -> None:
    with pytest.raises(ScraperError):
        ComeetScraper(slug)


def test_reads_a_company_page(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_page(
        _position(),
        _position(
            "27.67B-3F.400", "Data Engineer", workplace_type="Hybrid", employment_type="Part-time",
            experience_level="Mid-Senior level",
            location={"name": "Tel Aviv", "country": "IL", "city": "Tel Aviv", "state": None, "is_remote": False},
            url_active_page="https://enlightenergy.co.il/careers/?comeet_pos=27.67B-3F.400",
        ),
    ))

    first, second = ComeetScraper("enlightenergy/99.006").fetch()

    assert first.global_id == "comeet:99.006/C2.673"
    assert str(first.url) == f"{PAGE}/asset-manager/C2.673"
    assert (first.title, first.company, str(first.company_website)) == (
        "Asset Manager", "Enlight", "https://www.enlightenergy.co.il/",
    )
    assert (first.location, first.country_iso) == ("Sweden", "SE")
    assert first.locations == [JobLocation(label="Sweden", country_iso="SE")]
    assert (first.workplace_type, first.is_remote) == ("remote", True)
    assert (first.department, first.employment_type, first.commitment) == ("Asset Management", "FULL_TIME", "Full-time")
    assert first.source_updated_at == datetime(2026, 12, 14, 9, 40, 55, tzinfo=UTC)
    assert first.description == "Description\nRun our wind farms.\n\nRequirements\nFive years in asset management"
    assert second.ats_id == "99.006/27.67B-3F.400"
    assert str(second.url) == "https://enlightenergy.co.il/careers/?comeet_pos=27.67B-3F.400"
    assert (second.location, second.country_iso, second.workplace_type, second.is_remote) == (
        "Tel Aviv", "IL", "hybrid", None,
    )
    assert (second.employment_type, second.commitment) == ("PART_TIME", "Part-time")
    assert (first.raw, second.raw) == (None, {"experience_level": "Mid-Senior level"})
    assert len(httpx_mock.get_requests()) == 1


def test_the_catalog_name_comes_first_and_descriptions_can_be_left_out(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_page(_position()))

    (job,) = ComeetScraper(PAGE, company_name=" Enlight  Renewable Energy ", include_descriptions=False).fetch()

    assert job.company == "Enlight Renewable Energy"
    assert job.description is None


def test_leaves_out_positions_for_employees_and_unreadable_ones(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_page(
        _position(),
        _position("C2.674", is_internal=True),
        _position("not-a-uid"),
        _position("C2.675", name=""),
        _position("C2.676", url_active_page=None, url_comeet_hosted_page="http://insecure.example/x"),
    ))

    jobs = ComeetScraper("enlightenergy/99.006").fetch()

    assert [job.ats_id for job in jobs] == ["99.006/C2.673"]


def test_falls_back_to_the_hosted_page_and_the_position_company(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_page(
        _position(url_active_page=None, location=None, workplace_type=None, employment_type="Seasonal"),
        company={"website": "https://www.comeet.com/jobs/enlightenergy/99.006"},
    ))

    (job,) = ComeetScraper("enlightenergy/99.006").fetch()

    assert str(job.url) == f"{PAGE}/asset-manager/C2.673"
    assert (job.company, job.company_website, job.location, job.workplace_type) == ("Enlight", None, None, None)
    assert (job.employment_type, job.commitment) == (None, "Seasonal")


def test_an_unknown_company_is_sent_home(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, status_code=302, headers={"Location": "https://www.comeet.com/"})

    with pytest.raises(CompanyNotFoundError):
        ComeetScraper("enlightenergy/99.006").fetch()


def test_a_company_without_positions_has_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_page())

    assert ComeetScraper("enlightenergy/99.006").fetch() == []


@pytest.mark.parametrize(
    "page",
    ["<html><body>Maintenance</body></html>", "<script>COMPANY_DATA = {broken;\nCOMPANY_POSITIONS_DATA = [];</script>"],
)
def test_a_page_without_company_data_fails(httpx_mock, page: str) -> None:
    httpx_mock.add_response(url=PAGE, text=page)

    with pytest.raises(ScraperError, match="no company data"):
        ComeetScraper("enlightenergy/99.006").fetch()


def test_a_page_whose_positions_cannot_be_read_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_page(_position("not-a-uid"), _position("C2.674", name=" ")))

    with pytest.raises(ScraperError, match="none could be read"):
        ComeetScraper("enlightenergy/99.006").fetch()
