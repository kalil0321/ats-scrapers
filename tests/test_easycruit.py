"""Unit tests for the Visma EasyCruit XML scraper."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.easycruit import EasyCruitScraper, parse_easycruit_tenant

LIST_XML = """<?xml version="1.0" encoding="UTF-8"?>
<VacancyList generated="2026-12-22T23:13:11" xmlns="urn:EasyCruit">
  <Vacancy id="3672181" date_start="2026-11-26" date_end="2026-12-31" reference_number="REF-1" date_modified="2026-11-26 11:07:55">
    <Versions>
      <Version language="da">
        <Title>Elektriker</Title>
        <AlternativeCompanyName>Aalborg Portland A/S</AlternativeCompanyName>
        <ApplicationDeadline>31-12-2026</ApplicationDeadline>
        <Location>Aalborg</Location>
        <Engagement>Fuldtid</Engagement>
        <DailyHours>Heltid</DailyHours>
        <Region><Country id="58" name="Danmark"><County id="509">Region Nordjylland</County></Country></Region>
      </Version>
      <Version language="en">
        <Title>Electrical Engineer</Title>
        <AlternativeCompanyName>Aalborg Portland A/S</AlternativeCompanyName>
        <ApplicationDeadline>31-12-2026</ApplicationDeadline>
        <Location>Aalborg</Location>
        <Engagement>Full-time</Engagement>
        <DailyHours/>
        <Region><Country id="58" name="Denmark"><County id="509">North Jutland</County></Country></Region>
      </Version>
    </Versions>
    <Departments>
      <Department id="130141">
        <Name>Maintenance</Name>
        <VacancyURL>https://aalborgportland.easycruit.com/vacancy/3672181/130141</VacancyURL>
        <ApplicationURL>https://aalborgportland.easycruit.com/vacancy/application/3672181/130141</ApplicationURL>
      </Department>
    </Departments>
  </Vacancy>
  <Vacancy id="3682035" date_start="2026-11-25" date_end="2026-12-25">
    <Versions>
      <Version language="nb">
        <Title>Tilkallingsvikar</Title>
        <Location>Molde</Location>
        <Engagement>Vikar</Engagement>
      </Version>
    </Versions>
    <Departments>
      <Department id="130141">
        <Name>Operations</Name>
        <VacancyURL>https://aalborgportland.easycruit.com/vacancy/3682035/130141</VacancyURL>
      </Department>
    </Departments>
  </Vacancy>
</VacancyList>
"""

DETAIL_XML_1 = """<?xml version="1.0" encoding="UTF-8"?>
<Vacancy generated="2026-12-22T23:22:05" xmlns="urn:EasyCruit" id="3672181" date_start="2026-11-26" date_end="2026-12-31">
  <Versions>
    <Version language="en">
      <Title>Electrical Engineer</Title>
      <AlternativeCompanyName>Aalborg Portland A/S</AlternativeCompanyName>
      <Location>Aalborg</Location>
      <Engagement>Full-time</Engagement>
      <Description>&lt;p&gt;&lt;strong&gt;Role overview&lt;/strong&gt;&lt;/p&gt;&lt;ul&gt;&lt;li&gt;PLC maintenance&lt;/li&gt;&lt;li&gt;Automation&lt;/li&gt;&lt;/ul&gt;</Description>
      <Region><Country id="58" name="Denmark"><County id="509">North Jutland</County></Country></Region>
    </Version>
  </Versions>
  <Departments>
    <Department id="130141">
      <Name>Maintenance</Name>
      <VacancyURL>https://aalborgportland.easycruit.com/vacancy/3672181/130141</VacancyURL>
      <ApplicationURL>https://aalborgportland.easycruit.com/vacancy/application/3672181/130141</ApplicationURL>
    </Department>
  </Departments>
</Vacancy>
"""


def test_parse_easycruit_tenant() -> None:
    assert parse_easycruit_tenant("kongsberg") == "kongsberg"
    assert parse_easycruit_tenant("https://kongsberg.easycruit.com") == "kongsberg"
    assert parse_easycruit_tenant("https://kongsberg.easycruit.com/vacancy/3635537/207873") == "kongsberg"
    assert parse_easycruit_tenant("https://LAT-Nitrogen.easycruit.com/export/xml/vacancy/list.xml") == "lat-nitrogen"

    for bad in ("www", "https://www.easycruit.com", "https://example.com", "ftp://kongsberg.easycruit.com", ""):
        with pytest.raises(ScraperError):
            parse_easycruit_tenant(bad)


def test_fetch_without_descriptions() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://aalborgportland.easycruit.com/export/xml/vacancy/list.xml"
        return httpx.Response(200, text=LIST_XML, headers={"content-type": "text/xml"})

    scraper = EasyCruitScraper("aalborgportland", include_descriptions=False)
    scraper.transport = httpx.MockTransport(handler)
    jobs = scraper.fetch()

    assert len(jobs) == 2
    first = jobs[0]
    assert first.ats_type is ATSType.EASYCRUIT
    assert first.ats_id == "3672181"
    assert first.title == "Electrical Engineer"
    assert first.company == "Aalborg Portland A/S"
    assert first.department == "Maintenance"
    assert first.location == "Aalborg, North Jutland, Denmark"
    assert first.country_iso == "DK"
    assert first.employment_type == "FULL_TIME"
    assert first.posted_at == datetime(2026, 11, 26, tzinfo=UTC)
    assert str(first.url) == "https://aalborgportland.easycruit.com/vacancy/3672181/130141"
    assert str(first.apply_url) == "https://aalborgportland.easycruit.com/vacancy/application/3672181/130141"
    assert first.description is None

    second = jobs[1]
    assert second.ats_id == "3682035"
    assert second.employment_type == "TEMPORARY"


def test_fetch_with_descriptions_drops_closed_vacancy() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/export/xml/vacancy/list.xml":
            return httpx.Response(200, text=LIST_XML, headers={"content-type": "text/xml"})
        if path == "/export/xml/vacancy/3672181.xml":
            return httpx.Response(200, text=DETAIL_XML_1, headers={"content-type": "text/xml"})
        if path == "/export/xml/vacancy/3682035.xml":
            return httpx.Response(404, text="Page not found init")
        raise AssertionError(f"Unexpected request: {request.url}")

    scraper = EasyCruitScraper("aalborgportland", include_descriptions=True)
    scraper.transport = httpx.MockTransport(handler)
    jobs = scraper.fetch()

    assert len(jobs) == 1
    assert jobs[0].ats_id == "3672181"
    assert jobs[0].description is not None
    assert "Role overview\nPLC maintenance\nAutomation" in jobs[0].description


def test_fetch_404_raises_company_not_found() -> None:
    scraper = EasyCruitScraper("missing-co", include_descriptions=False)
    scraper.transport = httpx.MockTransport(lambda req: httpx.Response(404, text="Page not found init", request=req))
    with pytest.raises(CompanyNotFoundError):
        scraper.fetch()


def test_fetch_rejects_xxe_and_malformed_xml() -> None:
    for body in (
        '<!DOCTYPE foo [<!ENTITY xxe "bad">]><VacancyList/>',
        "<VacancyList><unclosed>",
        "<html/>",
    ):
        scraper = EasyCruitScraper("kongsberg", include_descriptions=False)
        scraper.transport = httpx.MockTransport(lambda req, b=body: httpx.Response(200, text=b, request=req))
        with pytest.raises(ScraperError):
            scraper.fetch()


def test_get_details_and_description_contracts() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/export/xml/vacancy/3672181.xml":
            return httpx.Response(200, text=DETAIL_XML_1, headers={"content-type": "text/xml"})
        if request.url.path == "/export/xml/vacancy/999.xml":
            return httpx.Response(404, text="Page not found init")
        return httpx.Response(500, text="boom")

    scraper = EasyCruitScraper("aalborgportland", include_descriptions=False)
    scraper.transport = httpx.MockTransport(handler)

    stub = Job(
        url="https://aalborgportland.easycruit.com/vacancy/3672181/130141",
        title="Electrical Engineer",
        company="Custom Employer Name",
        ats_type=ATSType.EASYCRUIT,
    )
    enriched = scraper.get_details(stub)
    assert enriched.uuid == stub.uuid
    assert enriched.company == "Custom Employer Name"
    assert enriched.description is not None and "PLC maintenance" in enriched.description

    assert scraper.get_description(stub) == enriched.description
    assert stub.ats_id == "3672181"
    assert stub.country_iso == "DK"

    closed_job = Job(
        url="https://aalborgportland.easycruit.com/vacancy/999/130141",
        title="Closed Role",
        company="Aalborg Portland",
        ats_type=ATSType.EASYCRUIT,
        ats_id="999",
    )
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed_job)
    assert scraper.get_description(closed_job) is None

    bad_host_job = Job(
        url="https://example.com/vacancy/3672181",
        title="Bad Host",
        company="Example",
        ats_type=ATSType.EASYCRUIT,
        ats_id="3672181",
    )
    with pytest.raises(DetailFetchError):
        scraper.get_details(bad_host_job)

    err_job = Job(
        url="https://aalborgportland.easycruit.com/vacancy/500/130141",
        title="Server Error",
        company="Aalborg Portland",
        ats_type=ATSType.EASYCRUIT,
        ats_id="500",
    )
    with pytest.raises(DetailFetchError) as exc_info:
        scraper.get_details(err_job)
    assert exc_info.value.status_code == 500


def test_get_details_clears_stale_employment_type_when_ambiguous() -> None:
    ambiguous_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <Vacancy xmlns="urn:EasyCruit" id="3672181">
      <Versions>
        <Version language="en">
          <Title>Nurse</Title>
          <Engagement>Full-time / Part-time</Engagement>
          <Description>&lt;p&gt;Flexible hours.&lt;/p&gt;</Description>
        </Version>
      </Versions>
    </Vacancy>
    """
    scraper = EasyCruitScraper("aalborgportland")
    scraper.transport = httpx.MockTransport(lambda req: httpx.Response(200, text=ambiguous_xml, request=req))
    stale = Job(
        url="https://aalborgportland.easycruit.com/vacancy/3672181/130141",
        title="Nurse",
        company="Hospital",
        ats_type=ATSType.EASYCRUIT,
        ats_id="3672181",
        employment_type="FULL_TIME",
    )
    enriched = scraper.get_details(stale)
    assert enriched.employment_type is None


def test_permanent_engagement_does_not_override_part_time_or_fabricate_full_time() -> None:
    xml_body = """<?xml version="1.0" encoding="UTF-8"?>
    <VacancyList xmlns="urn:EasyCruit">
      <Vacancy id="101">
        <Versions>
          <Version language="nb">
            <Title>Sykepleier</Title>
            <Location>Oslo</Location>
            <Engagement>Fast stilling</Engagement>
            <DailyHours>Deltid</DailyHours>
            <Region><Country name="Norge"/></Region>
          </Version>
        </Versions>
      </Vacancy>
      <Vacancy id="102">
        <Versions>
          <Version language="da">
            <Title>Elektriker</Title>
            <Location>Aalborg</Location>
            <Engagement>Permanent</Engagement>
            <DailyHours/>
            <Region><Country name="Danmark"/></Region>
          </Version>
        </Versions>
      </Vacancy>
    </VacancyList>
    """
    scraper = EasyCruitScraper("molde", include_descriptions=False)
    scraper.transport = httpx.MockTransport(lambda req: httpx.Response(200, text=xml_body, request=req))
    jobs = scraper.fetch()
    assert len(jobs) == 2
    assert jobs[0].employment_type == "PART_TIME"
    assert jobs[0].country_iso == "NO"
    assert jobs[1].employment_type is None
    assert jobs[1].country_iso == "DK"
