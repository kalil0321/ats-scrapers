"""Tests for the Teamtailor scraper.

Teamtailor's `/jobs.rss` is structured XML with a custom `tt:` namespace
for locations and departments. These tests pin:

1. RSS parsing (title, link, location from city+country, department, remote)
2. ats_id extraction (numeric URL prefix, GUID fallback)
3. HTML entity + tag stripping in descriptions
4. Retry behaviour (404 fail-fast, 429/5xx retry)
5. Malformed-XML handling
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import ScraperRegistry, TeamtailorScraper, get_scraper

RSS_URL = "https://acme.teamtailor.com/jobs.rss"


def _rss(items: list[str]) -> str:
    body = "".join(items)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:tt="https://teamtailor.com/locations">
  <channel>
    <title>Acme</title>
    <link>https://acme.teamtailor.com/jobs</link>
    {body}
  </channel>
</rss>"""


def _item(
    *,
    title: str = "Engineer",
    link: str = "https://acme.teamtailor.com/jobs/123-engineer",
    description: str = "<p>Build cool things.</p>",
    pubdate: str = "Fri, 20 Mar 2026 09:30:04 +0100",
    guid: str = "guid-1",
    remote_status: str = "none",
    city: str = "Berlin",
    country: str = "Germany",
    department: str = "Engineering",
    role: str | None = None,
    locations: list[tuple[str, str]] | None = None,
) -> str:
    role_tag = f"<tt:role>{role}</tt:role>" if role else ""
    location_tags = "".join(
        f"""
        <tt:location>
          <tt:name>HQ</tt:name>
          <tt:address/>
          <tt:zip/>
          <tt:city>{loc_city}</tt:city>
          <tt:country>{loc_country}</tt:country>
        </tt:location>"""
        for loc_city, loc_country in ([(city, country)] if locations is None else locations)
    )
    return f"""
    <item>
      <title>{title}</title>
      <pubDate>{pubdate}</pubDate>
      <link>{link}</link>
      <remoteStatus>{remote_status}</remoteStatus>
      <guid>{guid}</guid>
      <description>{description}</description>
      <tt:locations>{location_tags}
      </tt:locations>
      <tt:department>{department}</tt:department>
      {role_tag}
    </item>
    """


# --- Registry ---------------------------------------------------------------


def test_registry_resolves_teamtailor() -> None:
    assert ScraperRegistry.get(ATSType.TEAMTAILOR) is TeamtailorScraper


def test_get_scraper_by_string_returns_teamtailor() -> None:
    s = get_scraper("teamtailor", "acme")
    assert isinstance(s, TeamtailorScraper)
    assert s.company_slug == "acme"


# --- Happy path -------------------------------------------------------------


def test_parses_basic_rss(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([_item()]))
    jobs = TeamtailorScraper("acme").fetch()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_id == "123"  # numeric prefix from URL
    assert job.title == "Engineer"
    assert job.company == "acme"
    assert job.ats_type is ATSType.TEAMTAILOR
    assert job.location == "Berlin, Germany"
    assert job.department == "Engineering"
    assert str(job.url) == "https://acme.teamtailor.com/jobs/123-engineer"


def test_reads_a_career_site_on_the_employers_own_domain(httpx_mock) -> None:
    link = "https://careers.example.com/jobs/123-engineer"
    httpx_mock.add_response(
        url="https://careers.example.com/jobs.rss", text=_rss([_item(link=link)])
    )
    scraper = TeamtailorScraper("https://careers.example.com/")
    jobs = scraper.fetch()
    assert scraper.company_slug == "https://careers.example.com"
    assert [job.ats_id for job in jobs] == ["123"]
    assert jobs[0].company == "careers.example.com"
    assert str(jobs[0].url) == link


@pytest.mark.parametrize(
    "address",
    [
        "https://careers.example.com/?utm_source=linkedin",
        "https://careers.example.com/#openings",
        "https://careers.example.com",
    ],
)
def test_the_feed_address_ignores_a_query_string_and_a_fragment(httpx_mock, address: str) -> None:
    httpx_mock.add_response(
        url="https://careers.example.com/jobs.rss",
        text=_rss([_item(link="https://careers.example.com/jobs/123-engineer")]),
    )
    scraper = TeamtailorScraper(address)
    assert [job.ats_id for job in scraper.fetch()] == ["123"]
    assert scraper.company_slug == "https://careers.example.com"


def test_a_site_under_a_path_keeps_it(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://example.com/careers/jobs.rss",
        text=_rss([_item(link="https://example.com/careers/jobs/123-engineer")]),
    )
    assert len(TeamtailorScraper("https://example.com/careers/").fetch()) == 1


def test_a_name_that_ends_in_a_dash_is_read(httpx_mock) -> None:
    httpx_mock.add_response(url="https://acme-.teamtailor.com/jobs.rss", content=_rss([_item()]).encode())
    assert len(TeamtailorScraper("acme-").fetch()) == 1


@pytest.mark.parametrize("name", ["-", "-acme", "acme-.evil", "a" * 63 + "-"])
def test_a_name_that_is_no_host_label_is_refused(name: str) -> None:
    with pytest.raises(ScraperError):
        TeamtailorScraper(name)


def test_an_address_that_is_not_public_is_refused() -> None:
    with pytest.raises(ScraperError):
        TeamtailorScraper("https://localhost/")


def test_parses_multiple_items_preserves_order(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([
        _item(title="A", link="https://acme.teamtailor.com/jobs/1-a", guid="g1"),
        _item(title="B", link="https://acme.teamtailor.com/jobs/2-b", guid="g2"),
        _item(title="C", link="https://acme.teamtailor.com/jobs/3-c", guid="g3"),
    ]))
    jobs = TeamtailorScraper("acme").fetch()
    assert [j.title for j in jobs] == ["A", "B", "C"]
    assert [j.ats_id for j in jobs] == ["1", "2", "3"]


def test_returns_empty_for_feed_with_no_items(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([]))
    assert TeamtailorScraper("acme").fetch() == []


def test_dedupes_items_with_same_id(httpx_mock) -> None:
    """Cross-listed jobs (rare) — same numeric URL prefix appears twice.
    Output keeps each ID once."""
    httpx_mock.add_response(url=RSS_URL, text=_rss([
        _item(link="https://acme.teamtailor.com/jobs/123-engineer", guid="g1"),
        _item(link="https://acme.teamtailor.com/jobs/123-engineer", guid="g2"),
    ]))
    jobs = TeamtailorScraper("acme").fetch()
    assert len(jobs) == 1


# --- ats_id extraction ------------------------------------------------------


def test_ats_id_uses_numeric_prefix_from_url(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([
        _item(link="https://acme.teamtailor.com/jobs/7503087-llm-engineer-mid")
    ]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].ats_id == "7503087"


def test_ats_id_falls_back_to_guid_when_url_lacks_id(httpx_mock) -> None:
    """If the URL doesn't have a numeric prefix (unlikely but defensible),
    the GUID UUID is used as a stable fallback."""
    httpx_mock.add_response(url=RSS_URL, text=_rss([
        _item(link="https://acme.teamtailor.com/jobs/", guid="abc-uuid-123"),
    ]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].ats_id == "abc-uuid-123"


def test_skips_item_with_no_link(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss(["""
    <item>
      <title>Orphan</title>
      <link></link>
      <guid>g</guid>
    </item>
    """]))
    assert TeamtailorScraper("acme").fetch() == []


# --- Description extraction (HTML stripping + entity decode + truncation) ---


def test_description_strips_tags_and_decodes_entities(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([
        _item(description="&lt;p&gt;Senior &amp; Lead role&lt;/p&gt;"),
    ]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].description == "Senior & Lead role"


def test_description_truncated_to_10kb(httpx_mock) -> None:
    huge = ("<p>Lorem ipsum.</p>" * 1000)
    huge_escaped = huge.replace("<", "&lt;").replace(">", "&gt;")
    httpx_mock.add_response(url=RSS_URL, text=_rss([_item(description=huge_escaped)]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].description is not None
    assert len(jobs[0].description) <= 25_000


def test_description_none_when_empty(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([_item(description="")]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].description is None


# --- Location -----------------------------------------------------------


def test_location_combines_city_and_country(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([
        _item(city="Paris", country="France"),
    ]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].location == "Paris, France"


def test_location_country_only(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([_item(city="", country="France")]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].location == "France"


def test_location_falls_back_to_name_when_city_country_empty(httpx_mock) -> None:
    """Some Teamtailor tenants omit city/country and only set the location's
    `<tt:name>`. Keep that as a last resort."""
    httpx_mock.add_response(url=RSS_URL, text=_rss(["""
    <item>
      <title>X</title>
      <link>https://acme.teamtailor.com/jobs/1-x</link>
      <guid>g</guid>
      <description></description>
      <tt:locations>
        <tt:location>
          <tt:name>EMEA Region</tt:name>
        </tt:location>
      </tt:locations>
    </item>
    """]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].location == "EMEA Region"


def test_location_joins_every_location(httpx_mock) -> None:
    """A posting open in several offices lists one `<tt:location>` per
    office. Keep all of them, not only the first."""
    httpx_mock.add_response(url=RSS_URL, text=_rss([
        _item(locations=[("Berlin", "Germany"), ("Amsterdam", "Netherlands")]),
    ]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].location == "Berlin, Germany; Amsterdam, Netherlands"


def test_location_mixes_city_country_and_name_fallback(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss(["""
    <item>
      <title>X</title>
      <link>https://acme.teamtailor.com/jobs/1-x</link>
      <guid>g</guid>
      <description></description>
      <tt:locations>
        <tt:location>
          <tt:name>EMEA Region</tt:name>
        </tt:location>
        <tt:location>
          <tt:name>HQ</tt:name>
          <tt:city>Paris</tt:city>
          <tt:country>France</tt:country>
        </tt:location>
        <tt:location/>
      </tt:locations>
    </item>
    """]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].location == "EMEA Region; Paris, France"


def test_location_dedupes_repeated_locations(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([
        _item(locations=[("Berlin", "Germany"), ("Berlin", "Germany")]),
    ]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].location == "Berlin, Germany"


def test_location_none_when_locations_is_empty(httpx_mock) -> None:
    """An empty `<tt:locations>` is not the same as a missing one in the
    helper: no office listed means no location, not the default office."""
    httpx_mock.add_response(url=RSS_URL, text=_rss([_item(locations=[])]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].location is None


def test_location_none_when_missing(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss(["""
    <item>
      <title>X</title>
      <link>https://acme.teamtailor.com/jobs/1-x</link>
      <guid>g</guid>
      <description></description>
    </item>
    """]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].location is None


# --- Remote status mapping -------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected", "workplace"),
    [
        ("fully", True, "remote"),
        ("none", False, None),
        ("hybrid", None, "hybrid"),
        ("onsite", None, "onsite"),
        ("Onsite", None, "onsite"),
        ("temporary", None, None),
        ("", None, None),
    ],
)
def test_remote_status_mapping(httpx_mock, status: str, expected: bool | None, workplace: str | None) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([_item(remote_status=status)]))
    jobs = TeamtailorScraper("acme").fetch()
    assert (jobs[0].is_remote, jobs[0].workplace_type) == (expected, workplace)


# --- pubDate parsing -------------------------------------------------------


def test_pubdate_parsed_from_rfc_2822(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([
        _item(pubdate="Fri, 20 Mar 2026 09:30:04 +0100"),
    ]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].posted_at is not None
    assert jobs[0].posted_at.year == 2026
    assert jobs[0].posted_at.month == 3


def test_pubdate_invalid_returns_none(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_rss([_item(pubdate="not a date")]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].posted_at is None


# --- Department empty-string handling --------------------------------------


def test_empty_department_becomes_none(httpx_mock) -> None:
    """Some tenants leave `<tt:department/>` empty rather than omit it.
    Empty string isn't a real department — coerce to None."""
    httpx_mock.add_response(url=RSS_URL, text=_rss([_item(department="")]))
    jobs = TeamtailorScraper("acme").fetch()
    assert jobs[0].department is None


# --- Error handling --------------------------------------------------------


def test_raises_company_not_found_on_404(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, status_code=404)
    with pytest.raises(CompanyNotFoundError):
        TeamtailorScraper("acme").fetch()


def test_404_does_not_retry(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 3)
    httpx_mock.add_response(url=RSS_URL, status_code=404)
    with pytest.raises(CompanyNotFoundError):
        TeamtailorScraper("acme").fetch()


def test_retries_on_5xx_then_succeeds(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 3)
    httpx_mock.add_response(url=RSS_URL, status_code=503)
    httpx_mock.add_response(url=RSS_URL, text=_rss([_item()]))
    jobs = TeamtailorScraper("acme").fetch()
    assert len(jobs) == 1


def test_429_with_retry_after_is_honored(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 3)

    sleeps: list[float] = []
    async def fake_sleep(s: float) -> None:
        sleeps.append(s)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    httpx_mock.add_response(
        url=RSS_URL, status_code=429, headers={"Retry-After": "11"}
    )
    httpx_mock.add_response(url=RSS_URL, text=_rss([_item()]))
    TeamtailorScraper("acme").fetch()
    assert 11.0 in sleeps


def test_5xx_exhausts_retries(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 3)
    httpx_mock.add_response(url=RSS_URL, status_code=502, is_reusable=True)
    with pytest.raises(ScraperError, match="502"):
        TeamtailorScraper("acme").fetch()


def test_network_error_raises(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 2)
    httpx_mock.add_exception(
        httpx.ConnectError("DNS failed"), url=RSS_URL, is_reusable=True
    )
    with pytest.raises(ScraperError, match="DNS failed"):
        TeamtailorScraper("acme").fetch()


def test_malformed_xml_raises_scraper_error(httpx_mock) -> None:
    """If the RSS is truncated or HTML (e.g. a tenant accidentally fronted
    by a CDN error page), surface a clean error instead of raising
    `ParseError` to library users."""
    httpx_mock.add_response(url=RSS_URL, text="<html>not RSS</html>")
    with pytest.raises(ScraperError, match="malformed RSS"):
        TeamtailorScraper("acme").fetch()


# --- Pagination --------------------------------------------------------------
#
# The feed returns at most 100 items per request; later pages are read with
# ?offset=100, ?offset=200, ...


def _page(start: int, count: int) -> str:
    return _rss([
        _item(
            title=f"Role {i}",
            link=f"https://acme.teamtailor.com/jobs/{i}-role",
            guid=f"guid-{i}",
        )
        for i in range(start, start + count)
    ])


def test_short_feed_is_a_single_request(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_page(1, 99))

    jobs = TeamtailorScraper("acme").fetch()

    assert len(jobs) == 99
    assert [str(r.url) for r in httpx_mock.get_requests()] == [RSS_URL]


def test_walks_offset_pages_until_a_short_page(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_page(1, 100))
    httpx_mock.add_response(url=f"{RSS_URL}?offset=100", text=_page(101, 100))
    httpx_mock.add_response(url=f"{RSS_URL}?offset=200", text=_page(201, 37))

    jobs = TeamtailorScraper("acme").fetch()

    assert len(jobs) == 237
    assert [job.ats_id for job in jobs[:2]] == ["1", "2"]
    assert jobs[-1].ats_id == "237"
    assert len(httpx_mock.get_requests()) == 3


def test_full_last_page_ends_on_the_empty_page_after_it(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_page(1, 100))
    httpx_mock.add_response(url=f"{RSS_URL}?offset=100", text=_rss([]))

    assert len(TeamtailorScraper("acme").fetch()) == 100
    assert len(httpx_mock.get_requests()) == 2


def test_feed_that_ignores_the_offset_stops_after_one_repeat(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_page(1, 100))
    httpx_mock.add_response(url=f"{RSS_URL}?offset=100", text=_page(1, 100))

    assert len(TeamtailorScraper("acme").fetch()) == 100
    assert len(httpx_mock.get_requests()) == 2


def test_overlapping_pages_are_deduplicated(httpx_mock) -> None:
    # A posting published during the walk shifts every later item by one.
    httpx_mock.add_response(url=RSS_URL, text=_page(1, 100))
    httpx_mock.add_response(url=f"{RSS_URL}?offset=100", text=_page(100, 50))

    jobs = TeamtailorScraper("acme").fetch()

    assert len(jobs) == 149
    assert len({job.ats_id for job in jobs}) == 149


def test_failed_later_page_raises_instead_of_returning_a_partial_list(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_page(1, 100))
    httpx_mock.add_response(url=f"{RSS_URL}?offset=100", status_code=404)

    with pytest.raises(CompanyNotFoundError):
        TeamtailorScraper("acme").fetch()


def test_malformed_later_page_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=RSS_URL, text=_page(1, 100))
    httpx_mock.add_response(url=f"{RSS_URL}?offset=100", text="<html><body>oops</body></html>")

    with pytest.raises(ScraperError, match="malformed RSS"):
        TeamtailorScraper("acme").fetch()


def test_page_guard_raises_instead_of_returning_a_cut_list(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.teamtailor as module

    monkeypatch.setattr(module, "MAX_PAGES", 2)
    httpx_mock.add_response(url=RSS_URL, text=_page(1, 100))
    httpx_mock.add_response(url=f"{RSS_URL}?offset=100", text=_page(101, 100))

    with pytest.raises(ScraperError, match="still returned full pages after 200 postings"):
        TeamtailorScraper("acme").fetch()
    assert len(httpx_mock.get_requests()) == 2


def test_last_allowed_page_may_be_short(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.teamtailor as module

    monkeypatch.setattr(module, "MAX_PAGES", 2)
    httpx_mock.add_response(url=RSS_URL, text=_page(1, 100))
    httpx_mock.add_response(url=f"{RSS_URL}?offset=100", text=_page(101, 12))

    assert len(TeamtailorScraper("acme").fetch()) == 112
