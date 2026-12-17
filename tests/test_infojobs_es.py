"""Tests for the InfoJobs Spain scraper.

InfoJobs Spain is a React SPA whose listing pages embed the entire
search payload in ``window.__INITIAL_PROPS__ = JSON.parse("…");``.
The scraper extracts that hydration blob and parses ``offers[]``
directly — no DOM walking required. The site is gated by Distil +
Geetest, so the only transport is ``httpcloak``.

These tests exercise:

- The registry resolves the ``infojobs_es`` ATS type to the scraper.
- The hydration extractor handles the JSON-encoded-as-JSON shape.
- Card → Job mapping for every field the scraper populates.
- Spanish contract-type label → EmploymentType normalization.
- Teleworking label → ``is_remote`` inference (only when stated).
- Salary payload parsing (range / period / currency).
- Pagination stops on totalElements, three empty pages, or max_pages.
- ``httpcloak`` is monkey-patched — we never hit the live site.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from typing import Any

import pytest

from ats_scrapers.cloud_browser import CDPCloudBrowser, CloudBrowser, RenderedPage
from ats_scrapers.exceptions import ScraperError
from ats_scrapers.fetch import MAX_RETRY_AFTER
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import InfoJobsSpainScraper, ScraperRegistry
from ats_scrapers.scrapers.infojobs_es import (
    BROWSER_BLOCK_WAITS,
    _absolutize_link,
    _extract_initial_props,
    _fmt_amount,
    _infer_remote,
    _page_url,
    _parse_published_at,
    _parse_salary,
)

# --- live e2e ---------------------------------------------------------------


def test_live_e2e_fetches_real_infojobs_page() -> None:
    """Opt-in smoke test against the real InfoJobs Spain listing page.

    Normal CI keeps this skipped because it depends on the public site and
    httpcloak. Run with ``ATS_SCRAPERS_LIVE_E2E=1`` when reviewing the scraper PR.
    """
    if os.environ.get("ATS_SCRAPERS_LIVE_E2E") != "1":
        pytest.skip("set ATS_SCRAPERS_LIVE_E2E=1 to hit the real infojobs.net site")

    from importlib.util import find_spec

    if find_spec("httpcloak") is None:
        pytest.skip("httpcloak is required for live InfoJobs Spain e2e")

    import ats_scrapers.scrapers.infojobs_es as ij

    ij.MAX_RETRIES = 3
    ij.RETRY_BASE_DELAY = 1.5

    # One province, one page: a listing on one province is read whole, and
    # ``max_pages`` ends it there.
    jobs = InfoJobsSpainScraper(
        "infojobs_es", max_pages=1, timeout=30,
        listing_url="https://www.infojobs.net/ofertas-trabajo?provinceIds=44",
    ).fetch()

    assert jobs
    for job in jobs[:5]:
        assert job.ats_type is ATSType.INFOJOBSES
        assert job.ats_id
        assert job.title
        assert job.company
        assert str(job.url).startswith("https://www.infojobs.net/")
        print(job.title, job.company, job.location, job.url, sep=" | ")


# --- fixtures ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Collapse retry backoff so the timing-sensitive tests stay quick."""
    import ats_scrapers.scrapers.infojobs_es as ij
    monkeypatch.setattr(ij, "MAX_RETRIES", 1)
    monkeypatch.setattr(ij, "RETRY_BASE_DELAY", 0.0)
    monkeypatch.setattr(ij, "BROWSER_PAGE_DELAY", 0.0)
    monkeypatch.setattr(ij, "BROWSER_BLOCK_WAITS", (0.0,))
    monkeypatch.setattr(ij, "BROWSER_CHALLENGE_TIMEOUT", 0.0)
    monkeypatch.setattr(ij, "BROWSER_READ_GRACE", 0.0)


@pytest.fixture(autouse=True)
def _no_local_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real cloakbrowser would load the live site."""
    from ats_scrapers.scrapers import _cloakbrowser

    monkeypatch.setattr(_cloakbrowser, "is_enabled", lambda: False)


def _offer(
    *,
    code: str = "abc123def4567890abcdef0123456789",
    title: str = "Ingeniero de Software",
    description: str = "Buscamos un ingeniero senior.",
    city: str | None = "Madrid",
    link: str | None = None,
    contract_type: str | None = "Contrato indefinido",
    workday: str | None = "Jornada completa",
    teleworking: str | None = "Presencial",
    published_at: str = "2026-05-12T10:41:35Z",
    company_name: str = "Acme S.A.",
    company_link: str | None = "https://acme.ofertas-trabajo.infojobs.net",
    salary: dict[str, Any] | None = None,
    executive: bool = False,
    states: list[str] | None = None,
) -> dict[str, Any]:
    """Build an ``offer`` dict matching the live ``__INITIAL_PROPS__``
    schema. Extra keys are ignored by the scraper so we don't bother
    populating them in tests."""
    if link is None:
        link = f"//www.infojobs.net/madrid/ingeniero-software/of-i{code}"
    obj: dict[str, Any] = {
        "code": code,
        "title": title,
        "description": description,
        "city": city,
        "link": link,
        "contractType": contract_type,
        "workday": workday,
        "teleworking": teleworking,
        "publishedAt": published_at,
        "companyName": company_name,
        "companyLink": company_link,
        "states": states or [],
        "executive": executive,
    }
    if salary is not None:
        obj["salary"] = salary
    return obj


def _hydration_html(
    offers: list[dict[str, Any]], *, total_elements: int | None = None,
) -> str:
    """Wrap a list of offers in the double-encoded ``__INITIAL_PROPS__``
    shape the live site ships. We control the encoding here so the
    tests pin the exact JSON-as-string-as-JSON contract the parser
    relies on."""
    payload: dict[str, Any] = {"offers": offers, "search": {}}
    if total_elements is not None:
        payload["overview"] = {"totalElements": total_elements}
    inner = json.dumps(payload, ensure_ascii=False)
    quoted = json.dumps(inner, ensure_ascii=False)  # JS string literal
    return (
        '<html><head></head><body><script>'
        f'window.__INITIAL_PROPS__ = JSON.parse({quoted});'
        'window.__APP_CONFIG__ = {};'
        '</script></body></html>'
    )


class _FakeHttpcloakResponse:
    def __init__(self, *, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.content = text.encode("utf-8")


@pytest.fixture
def fake_httpcloak(monkeypatch: pytest.MonkeyPatch):
    """Patch ``httpcloak.get`` and ``importlib.find_spec`` so the
    scraper's transport layer goes through a per-test queue. The
    queue is exposed as ``fake.responses`` — push (page, html) pairs
    in the order pages will be requested."""

    class Fake:
        def __init__(self) -> None:
            self.responses: list[tuple[int, str] | tuple[int, str, int]] = []
            self.calls: list[str] = []
            self.proxies: list[str | None] = []

        def queue(
            self, *, html: str = "", status: int = 200,
        ) -> None:
            self.responses.append((status, html))

        def queue_status(self, status: int) -> None:
            self.responses.append((status, ""))

    fake = Fake()

    def fake_get(url: str, timeout: float = 30.0, proxy: str | None = None):
        del timeout  # ignored — the fake response is canned
        fake.calls.append(url)
        fake.proxies.append(proxy)
        if not fake.responses:
            return _FakeHttpcloakResponse(
                status_code=200,
                text=_hydration_html([], total_elements=0),
            )
        status, text, *_ = fake.responses.pop(0)
        return _FakeHttpcloakResponse(status_code=status, text=text)

    # Inject a stub ``httpcloak`` module so ``find_spec`` sees it and
    # the local import inside the scraper resolves to our fake. The
    # ``__spec__`` attribute has to be a real ModuleSpec (not None)
    # because ``importlib.util.find_spec`` raises ``ValueError`` when
    # a module is registered in ``sys.modules`` without one.
    import sys
    import types
    from importlib.machinery import ModuleSpec
    stub = types.ModuleType("httpcloak")
    stub.__spec__ = ModuleSpec("httpcloak", loader=None)
    stub.get = fake_get  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "httpcloak", stub)

    return fake


# --- registry & enum --------------------------------------------------------


def test_registry_resolves_infojobs_es() -> None:
    assert ScraperRegistry.get(ATSType.INFOJOBSES) is InfoJobsSpainScraper


def test_ats_type_value_is_infojobs_es() -> None:
    """The enum value is the storage path + CSV column suffix — pin it."""
    assert ATSType.INFOJOBSES.value == "infojobs_es"


# --- hydration extraction ---------------------------------------------------


def test_extract_initial_props_decodes_double_encoded_payload() -> None:
    """The live site wraps the JSON document in a JS string literal
    that's itself a JSON string. Verify the parser walks both layers."""
    html_text = _hydration_html([_offer()], total_elements=42)
    data = _extract_initial_props(html_text)
    assert isinstance(data, dict)
    assert data["overview"]["totalElements"] == 42
    assert len(data["offers"]) == 1
    assert data["offers"][0]["title"] == "Ingeniero de Software"


def test_extract_initial_props_raises_when_marker_missing() -> None:
    """Distil captcha pages don't contain the marker at all — raising
    surfaces the failure rather than silently returning zero jobs."""
    with pytest.raises(ScraperError, match="__INITIAL_PROPS__ not found"):
        _extract_initial_props("<html>captcha</html>")


def test_extract_initial_props_handles_escaped_quotes() -> None:
    """The description field commonly contains quotes (``\"Senior\"``)
    which double-encode through both JSON.parse layers. If the walker
    miscounts escapes, the payload terminates mid-string and parsing
    breaks. This pins the contract."""
    offers = [_offer(
        description='Texto con "comillas" y backslash \\ aquí.',
    )]
    html_text = _hydration_html(offers)
    data = _extract_initial_props(html_text)
    assert data["offers"][0]["description"].endswith("aquí.")


def test_extract_initial_props_allows_spaced_json_parse_argument() -> None:
    inner = json.dumps({"offers": [_offer()], "search": {}}, ensure_ascii=False)
    quoted = json.dumps(inner, ensure_ascii=False)
    html_text = (
        "<script>window.__INITIAL_PROPS__ = "
        f"JSON.parse(  {quoted}  );</script>"
    )

    data = _extract_initial_props(html_text)

    assert data["offers"][0]["title"] == "Ingeniero de Software"


def test_extract_initial_props_allows_single_quoted_json_parse_argument() -> None:
    inner = json.dumps({"offers": [_offer()], "search": {}}, ensure_ascii=False)
    quoted = "'" + inner.replace("\\", "\\\\").replace("'", "\\'") + "'"
    html_text = f"<script>window.__INITIAL_PROPS__ = JSON.parse({quoted});</script>"

    data = _extract_initial_props(html_text)

    assert data["offers"][0]["title"] == "Ingeniero de Software"


# --- happy path --------------------------------------------------------------


def test_parses_full_offer(fake_httpcloak) -> None:
    """Every field on a fully-populated offer maps to the right Job
    column. Pin the contract so a renamed/missed field surfaces here."""
    fake_httpcloak.queue(html=_hydration_html([_offer(
        code="2f89672b774743a64e1a69c040f988",
        title="Limpiador/a - Cala Millor",
        description="Únete a nuestro equipo.",
        city="Son Servera",
        link="//www.infojobs.net/son-servera/limpiador/of-i2f89672b774743a64e1a69c040f988?page=1",
        contract_type="Contrato indefinido",
        workday="Jornada completa",
        teleworking="Presencial",
        published_at="2026-05-12T10:41:35Z",
        company_name="Hipotels",
        salary={
            "range": {"min": 1200, "max": 1500},
            "period": "MONTH",
            "currency": "EUR",
            "type": "GROSS",
        },
    )], total_elements=1))

    jobs = InfoJobsSpainScraper("any", max_pages=1).fetch()
    assert len(jobs) == 1
    j = jobs[0]
    assert j.ats_type is ATSType.INFOJOBSES
    assert j.ats_id == "2f89672b774743a64e1a69c040f988"
    assert j.title == "Limpiador/a - Cala Millor"
    assert j.company == "Hipotels"
    assert j.location == "Son Servera"
    assert j.country_iso == "ES"
    assert j.language == "es"
    assert j.is_remote is False
    assert j.employment_type == "FULL_TIME"
    assert j.commitment == "Contrato indefinido"
    assert j.salary_currency == "EUR"
    assert j.salary_period == "MONTH"
    assert j.salary_min == 1200.0
    assert j.salary_max == 1500.0
    assert "1.200" in (j.salary_summary or "")
    assert "1.500" in (j.salary_summary or "")
    assert j.posted_at is not None
    assert j.posted_at.year == 2026 and j.posted_at.month == 5
    assert j.posted_at.tzinfo is UTC
    assert j.fetched_at.tzinfo is not None
    assert str(j.url).startswith("https://www.infojobs.net/son-servera/")
    assert j.raw is not None
    assert j.raw["workday"] == "Jornada completa"
    assert j.raw["modality"] == "Presencial"
    assert j.raw["contract_type"] == "Contrato indefinido"


def test_skips_offer_without_required_fields(fake_httpcloak) -> None:
    """Missing ``code``/``title``/``link`` should drop the row rather
    than ship a Job with bogus values. ``total_elements=0`` short-
    circuits pagination after the first empty page."""
    fake_httpcloak.queue(html=_hydration_html([
        {"title": "no code", "link": "/x"},
        _offer(code="real001", title="Real Job"),
    ], total_elements=1))
    jobs = InfoJobsSpainScraper("any", max_pages=1).fetch()
    assert [j.ats_id for j in jobs] == ["real001"]


# --- contract-type mapping ---------------------------------------------------


@pytest.mark.parametrize("label, expected", [
    ("Contrato indefinido", "FULL_TIME"),
    ("Indefinido", "FULL_TIME"),
    ("Contrato de duración determinada", "TEMPORARY"),
    ("Duración determinada", "TEMPORARY"),
    ("Contrato fijo discontinuo", "TEMPORARY"),
    ("Prácticas", "INTERN"),
    ("Becario", "INTERN"),
    ("Contrato de prácticas", "INTERN"),
    ("Otros contratos", "CONTRACT"),
    ("Autónomo", "CONTRACT"),
])
def test_contract_type_maps_to_employment_type(
    fake_httpcloak, label: str, expected: str,
) -> None:
    fake_httpcloak.queue(html=_hydration_html([
        _offer(contract_type=label),
    ], total_elements=1))
    jobs = InfoJobsSpainScraper("any", max_pages=1).fetch()
    assert jobs[0].employment_type == expected
    assert jobs[0].commitment == label


def test_unknown_contract_type_leaves_employment_type_none(
    fake_httpcloak,
) -> None:
    """A label we haven't mapped surfaces as ``commitment`` only —
    we don't want to silently coerce unknowns into FULL_TIME."""
    fake_httpcloak.queue(html=_hydration_html([
        _offer(contract_type="Voluntariado lunar"),
    ], total_elements=1))
    jobs = InfoJobsSpainScraper("any", max_pages=1).fetch()
    assert jobs[0].employment_type is None
    assert jobs[0].commitment == "Voluntariado lunar"


# --- teleworking → is_remote inference --------------------------------------


@pytest.mark.parametrize("label, expected", [
    ("Presencial", False),
    ("Híbrido", False),
    ("Remoto", True),
    ("100% remoto", True),
    ("Teletrabajo", True),
    (None, None),
    ("", None),
    ("Otra cosa", None),
])
def test_infer_remote(label, expected) -> None:
    assert _infer_remote(label) is expected


# --- salary parsing ---------------------------------------------------------


def test_parse_salary_full_range() -> None:
    smin, smax, cur, per, sm = _parse_salary({
        "range": {"min": 1200, "max": 1500},
        "period": "MONTH",
        "currency": "EUR",
    })
    assert smin == 1200.0 and smax == 1500.0
    assert cur == "EUR" and per == "MONTH"
    assert sm is not None and "€" in sm and "mes" in sm


def test_parse_salary_min_only() -> None:
    smin, smax, _cur, per, sm = _parse_salary({
        "range": {"min": 30000, "max": 0},
        "period": "YEAR",
        "currency": "EUR",
    })
    assert smin == 30000.0 and smax is None
    assert per == "YEAR"
    assert sm is not None and "desde" in sm and "año" in sm


def test_parse_salary_max_only() -> None:
    smin, smax, _cur, _per, sm = _parse_salary({
        "range": {"min": None, "max": 45000},
        "period": "YEAR",
        "currency": "EUR",
    })
    assert smin is None and smax == 45000.0
    assert sm is not None and "hasta" in sm


def test_parse_salary_missing_returns_all_none() -> None:
    assert _parse_salary(None) == (None, None, None, None, None)
    assert _parse_salary({}) == (None, None, None, None, None)
    # Range present but both bounds zero → no signal.
    assert _parse_salary({
        "range": {"min": 0, "max": 0},
        "period": "MONTH",
        "currency": "EUR",
    }) == (None, None, None, None, None)


def test_parse_salary_unknown_period_is_dropped() -> None:
    """An unrecognized period shouldn't smuggle a value into the Job —
    keep ``salary_period=None`` rather than guessing."""
    smin, smax, cur, per, _sm = _parse_salary({
        "range": {"min": 100, "max": 200},
        "period": "DECADE",
        "currency": "EUR",
    })
    assert smin == 100.0 and smax == 200.0
    assert cur == "EUR"
    assert per is None


@pytest.mark.parametrize(
    ("period", "label"), [("WEEK", "/ semana"), ("DAY", "/ día")],
)
def test_parse_salary_summary_includes_week_and_day_periods(
    period: str, label: str,
) -> None:
    _smin, _smax, _cur, parsed_period, summary = _parse_salary({
        "range": {"min": 100, "max": 200},
        "period": period,
        "currency": "EUR",
    })
    assert parsed_period == period
    assert summary is not None and label in summary


def test_fmt_amount_uses_spanish_thousands_separator() -> None:
    assert _fmt_amount(1500) == "1.500"
    assert _fmt_amount(45000) == "45.000"
    assert _fmt_amount(1_000_000) == "1.000.000"


# --- published_at parsing ---------------------------------------------------


def test_parse_published_at_iso_with_z() -> None:
    dt = _parse_published_at("2026-05-12T10:41:35Z")
    assert dt is not None
    assert (dt.year, dt.month, dt.day) == (2026, 5, 12)
    assert dt.tzinfo is UTC


def test_parse_published_at_normalizes_offsets_to_utc() -> None:
    dt = _parse_published_at("2026-05-12T12:41:35+02:00")
    assert dt is not None
    assert dt.tzinfo is UTC
    assert dt.hour == 10


def test_parse_published_at_invalid_returns_none() -> None:
    assert _parse_published_at(None) is None
    assert _parse_published_at("") is None
    assert _parse_published_at("not-a-date") is None


# --- link absolutization ----------------------------------------------------


@pytest.mark.parametrize("raw, expected", [
    ("//www.infojobs.net/path/of-iX", "https://www.infojobs.net/path/of-iX"),
    ("/path/of-iX", "https://www.infojobs.net/path/of-iX"),
    ("https://www.infojobs.net/x", "https://www.infojobs.net/x"),
    ("http://www.infojobs.net/x", "http://www.infojobs.net/x"),
])
def test_absolutize_link(raw: str, expected: str) -> None:
    assert _absolutize_link(raw) == expected


# --- pagination -------------------------------------------------------------


def test_paginates_until_total_elements(fake_httpcloak) -> None:
    """``totalElements`` from page 1 caps the loop early — we don't
    keep walking past the catalogue. ``max_pages`` is a safety net."""
    fake_httpcloak.queue(html=_hydration_html(
        [_offer(code=f"p1-{i}") for i in range(3)],
        total_elements=5,
    ))
    fake_httpcloak.queue(html=_hydration_html(
        [_offer(code=f"p2-{i}") for i in range(2)],
        total_elements=5,
    ))
    fake_httpcloak.queue(html=_hydration_html([], total_elements=5))
    jobs = InfoJobsSpainScraper("any", max_pages=10).fetch()
    assert len(jobs) == 5
    # Stopped after page 2 (5 jobs collected) — page 3 not fetched.
    assert len(fake_httpcloak.calls) == 2


def test_pagination_stops_on_three_consecutive_empty_pages(
    fake_httpcloak,
) -> None:
    """When ``totalElements`` is missing the loop has to fall back on
    a quiet-tail heuristic. Three empty pages in a row stops cleanly."""
    fake_httpcloak.queue(html=_hydration_html([_offer(code="x1")]))
    for _ in range(4):
        fake_httpcloak.queue(html=_hydration_html([]))
    jobs = InfoJobsSpainScraper("any", max_pages=10).fetch()
    assert [j.ats_id for j in jobs] == ["x1"]
    # 1 page with data + 3 empty pages before stopping.
    assert len(fake_httpcloak.calls) == 4


def test_max_pages_caps_the_loop(fake_httpcloak) -> None:
    """Even when every page returns data the scraper never goes past
    ``max_pages`` — bounding worst-case cost."""
    for i in range(5):
        fake_httpcloak.queue(html=_hydration_html([_offer(code=f"x{i}")]))
    jobs = InfoJobsSpainScraper("any", max_pages=2).fetch()
    assert len(jobs) == 2
    assert len(fake_httpcloak.calls) == 2


def test_max_pages_is_lower_bounded(fake_httpcloak) -> None:
    fake_httpcloak.queue(html=_hydration_html([_offer(code="x1")], total_elements=1))

    jobs = InfoJobsSpainScraper("any", max_pages=0).fetch()

    assert [j.ats_id for j in jobs] == ["x1"]
    assert len(fake_httpcloak.calls) == 1


def test_listing_url_preserves_existing_query_params() -> None:
    assert _page_url(
        "https://www.infojobs.net/ofertas-trabajo?province=9&page=7&q=python",
        2,
    ) == "https://www.infojobs.net/ofertas-trabajo?province=9&q=python&page=2"


def test_duplicate_codes_across_pages_are_deduped(fake_httpcloak) -> None:
    """The site occasionally bumps a featured offer back onto page 2;
    de-dup on ``code`` so consumers don't get the same Job twice."""
    fake_httpcloak.queue(html=_hydration_html([_offer(code="dup")], total_elements=2))
    fake_httpcloak.queue(html=_hydration_html(
        [_offer(code="dup"), _offer(code="other")],
        total_elements=2,
    ))
    fake_httpcloak.queue(html=_hydration_html([], total_elements=2))
    jobs = InfoJobsSpainScraper("any", max_pages=5).fetch()
    assert sorted(j.ats_id for j in jobs) == ["dup", "other"]


# --- httpcloak transport behavior -------------------------------------------


def test_page_one_hard_failure_raises(fake_httpcloak) -> None:
    """If we can't get past page 1 there's nothing to keep — raise
    so the caller knows the scrape didn't happen rather than ship []."""
    fake_httpcloak.queue_status(403)
    with pytest.raises(ScraperError):
        InfoJobsSpainScraper("any", max_pages=2).fetch()


def test_a_read_stopped_mid_catalogue_is_an_error(fake_httpcloak) -> None:
    fake_httpcloak.queue(html=_hydration_html(
        [_offer(code="early-1"), _offer(code="early-2")], total_elements=40,
    ))
    fake_httpcloak.queue_status(500)

    with pytest.raises(ScraperError, match="stopped at page 2 after 2 of 40 jobs"):
        InfoJobsSpainScraper("any", max_pages=10).fetch()


def test_a_captcha_mid_catalogue_is_a_blocked_error(fake_httpcloak) -> None:
    fake_httpcloak.queue(html=_hydration_html([_offer(code="x1")], total_elements=40))
    fake_httpcloak.queue(html="<html>No podemos identificar tu navegador</html>")

    with pytest.raises(ScraperError, match="captcha"):
        InfoJobsSpainScraper("any", max_pages=10).fetch()


# --- browser reads ----------------------------------------------------------


def _page_number(url: str) -> int:
    from urllib.parse import parse_qs, urlsplit

    return int(parse_qs(urlsplit(url).query)["page"][0])


class _FakePage:
    """A Playwright page that answers in-page fetches per page number.

    ``answers[n]`` is a list of ``(status, body)``; the last one repeats.
    ``_STALL`` never answers.
    """

    def __init__(self, answers: dict[int, list[tuple[int | None, str]]]) -> None:
        self.answers = answers
        self.visited: list[str] = []
        self.fetched: list[int] = []
        self.deadlines: list[int] = []

    async def goto(self, url: str, **kwargs: object) -> None:
        self.visited.append(url)

    async def content(self) -> str:
        return _hydration_html([])

    async def evaluate(self, script: str, arg: list[object]) -> dict[str, object]:
        url, deadline_ms = arg
        number = _page_number(str(url))
        self.fetched.append(number)
        self.deadlines.append(int(deadline_ms))  # type: ignore[call-overload]
        queue = self.answers.get(number) or [(200, _hydration_html([]))]
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        if status is None:
            await asyncio.sleep(3600)
        if status == 0:
            return {"status": 0, "body": "", "error": "AbortError: signal is aborted"}
        return {"status": status, "body": body}


_CAPTCHA = (405, "<html>¿Eres humano o un robot?</html>")
_STALL = (None, "")
_ABORTED = (0, "")


@pytest.fixture
def cloakbrowser_page(monkeypatch: pytest.MonkeyPatch):
    """Stand in for ``cloakbrowser.launch_async``; tests fill ``answers``."""
    import sys
    from types import SimpleNamespace

    from ats_scrapers.scrapers import _cloakbrowser

    page = _FakePage({})

    class Browser:
        closed = False

        async def new_page(self) -> _FakePage:
            return page

        async def close(self) -> None:
            Browser.closed = True

    async def launch_async(**kwargs: object) -> Browser:
        return Browser()

    monkeypatch.setattr(_cloakbrowser, "is_enabled", lambda: True)
    monkeypatch.setitem(sys.modules, "cloakbrowser", SimpleNamespace(launch_async=launch_async))
    page.browser = Browser  # type: ignore[attr-defined]
    return page


def test_the_browser_reads_on_where_plain_requests_stopped(
    fake_httpcloak, cloakbrowser_page,
) -> None:
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=3))
    fake_httpcloak.queue(html="<html>No podemos identificar tu navegador</html>")
    cloakbrowser_page.answers = {
        2: [(200, _hydration_html([_offer(code="p2")], total_elements=3))],
        3: [(200, _hydration_html([_offer(code="p3")], total_elements=3))],
    }

    jobs = InfoJobsSpainScraper("any", max_pages=10).fetch()

    assert [j.ats_id for j in jobs] == ["p1", "p2", "p3"]
    assert cloakbrowser_page.visited == ["https://www.infojobs.net/ofertas-trabajo?page=2"]
    assert cloakbrowser_page.fetched == [2, 3]
    assert cloakbrowser_page.browser.closed


def test_the_browser_reads_a_refused_page_again_after_a_wait(
    fake_httpcloak, cloakbrowser_page,
) -> None:
    fake_httpcloak.queue_status(403)
    cloakbrowser_page.answers = {
        1: [_CAPTCHA, (200, _hydration_html([_offer(code="p1")], total_elements=1))],
    }

    jobs = InfoJobsSpainScraper("any", max_pages=10).fetch()

    assert [j.ats_id for j in jobs] == ["p1"]
    assert cloakbrowser_page.fetched == [1, 1]


def test_a_captcha_that_stays_stops_the_browser_with_an_error(
    fake_httpcloak, cloakbrowser_page,
) -> None:
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=3))
    fake_httpcloak.queue_status(403)
    cloakbrowser_page.answers = {2: [_CAPTCHA]}

    with pytest.raises(ScraperError, match=r"stopped at page 2 after 1 of 3 jobs: .*captcha"):
        InfoJobsSpainScraper("any", max_pages=10).fetch()


@pytest.mark.parametrize("lost_read", [_STALL, _ABORTED], ids=["stalled", "aborted"])
def test_a_browser_read_without_an_answer_is_read_again(
    fake_httpcloak, cloakbrowser_page, lost_read,
) -> None:
    fake_httpcloak.queue_status(403)
    cloakbrowser_page.answers = {
        1: [lost_read, (200, _hydration_html([_offer(code="p1")], total_elements=1))],
    }

    jobs = InfoJobsSpainScraper("any", max_pages=10, timeout=0.05).fetch()

    assert [j.ats_id for j in jobs] == ["p1"]
    assert cloakbrowser_page.fetched == [1, 1]
    # The in-page fetch aborts itself at the scraper's timeout.
    assert cloakbrowser_page.deadlines == [50, 50]


def test_browser_reads_that_keep_stalling_fall_back_to_the_cloud_browser(
    fake_httpcloak, cloakbrowser_page,
) -> None:
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=2))
    fake_httpcloak.queue_status(403)
    cloakbrowser_page.answers = {2: [_STALL]}
    cloud = _FakeCloudBrowser(_FakePage({
        2: [(200, _hydration_html([_offer(code="p2")], total_elements=2))],
    }))

    jobs = InfoJobsSpainScraper(
        "any", max_pages=10, timeout=0.05, cloud_browser=cloud,
    ).fetch()

    assert [j.ats_id for j in jobs] == ["p1", "p2"]
    assert cloakbrowser_page.fetched == [2, 2]
    assert cloud.page.fetched == [2]


class _FakeCloudBrowser(CDPCloudBrowser):
    def __init__(self, page: _FakePage, *, session_pages: int | None = None) -> None:
        super().__init__()
        self.page = page
        self.sessions = 0
        self.session_pages = session_pages

    async def start_session(self, client):  # pragma: no cover - never reached
        raise AssertionError

    async def stop_session(self, client, session_id):  # pragma: no cover - never reached
        raise AssertionError

    async def run_page(self, action):
        self.sessions += 1
        if self.session_pages is None:
            return await action(self.page)
        page, limit = self.page, self.session_pages

        class EndingPage:
            reads = 0

            async def goto(self, url: str, **kwargs: object) -> None:
                await page.goto(url)

            async def content(self) -> str:
                return await page.content()

            async def evaluate(self, script: str, arg: list[object]) -> dict[str, object]:
                if EndingPage.reads == limit:
                    raise RuntimeError("Target page, context or browser has been closed")
                EndingPage.reads += 1
                return await page.evaluate(script, arg)

        return await action(EndingPage())


def test_a_refused_cloakbrowser_falls_back_to_the_cloud_browser(
    fake_httpcloak, cloakbrowser_page,
) -> None:
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=2))
    fake_httpcloak.queue_status(403)
    cloakbrowser_page.answers = {2: [_CAPTCHA]}
    cloud = _FakeCloudBrowser(_FakePage({
        2: [(200, _hydration_html([_offer(code="p2")], total_elements=2))],
    }))

    jobs = InfoJobsSpainScraper("any", max_pages=10, cloud_browser=cloud).fetch()

    assert [j.ats_id for j in jobs] == ["p1", "p2"]
    assert cloud.page.fetched == [2]


def test_an_ended_cloud_session_is_replaced_while_it_reads_pages(fake_httpcloak) -> None:
    fake_httpcloak.queue_status(403)
    cloud = _FakeCloudBrowser(_FakePage({
        n: [(200, _hydration_html([_offer(code=f"p{n}")], total_elements=3))]
        for n in (1, 2, 3)
    }), session_pages=2)

    jobs = InfoJobsSpainScraper("any", max_pages=10, cloud_browser=cloud).fetch()

    assert [j.ats_id for j in jobs] == ["p1", "p2", "p3"]
    assert cloud.sessions == 2
    assert cloud.page.visited == [
        "https://www.infojobs.net/ofertas-trabajo?page=1",
        "https://www.infojobs.net/ofertas-trabajo?page=3",
    ]


def test_a_cloud_browser_that_only_renders_is_refused() -> None:
    class RenderOnly(CloudBrowser):
        async def render(self, url: str) -> RenderedPage:
            return RenderedPage(html="", url=url)

    with pytest.raises(TypeError, match="CDPCloudBrowser"):
        InfoJobsSpainScraper("any", cloud_browser=RenderOnly())


def test_skips_gracefully_when_httpcloak_missing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """When the ``scrapers`` extra isn't installed we don't have a way
    past Distil. The scraper logs a warning and returns ``[]`` instead
    of crashing — pipeline keeps moving."""
    import importlib.util as _util
    real_find_spec = _util.find_spec

    def fake_find_spec(name, *a, **kw):
        if name == "httpcloak":
            return None
        return real_find_spec(name, *a, **kw)

    monkeypatch.setattr(_util, "find_spec", fake_find_spec)
    # Also ensure import-by-name fails even if a previous test stubbed
    # the module — drop it from sys.modules.
    import sys
    monkeypatch.delitem(sys.modules, "httpcloak", raising=False)

    with caplog.at_level("WARNING", logger="ats_scrapers.scrapers.infojobs_es"):
        jobs = InfoJobsSpainScraper("any", max_pages=1).fetch()
    assert jobs == []
    assert any("httpcloak" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(("label", "expected"), [
    ("Contrato de duración determinada", "fixed_term"), ("Contrato fijo discontinuo", "permanent"),
    ("Contrato autónomo", "independent_contractor"), ("Prácticas", "internship"),
    ("A tiempo parcial", None), ("Otros contratos", None),
])
def test_engagement_from_spanish_contract_labels(label, expected):
    job = InfoJobsSpainScraper("any")._parse_offer(_offer(contract_type=label))
    assert job.engagement_type == expected and job.raw["contract_type"] == label


# --- province slices and browser sessions -----------------------------------


def _listing_html(
    offers: list[dict[str, Any]],
    *,
    total: int | None = None,
    provinces: list[tuple[str, str, int]] | None = None,
    page: int | None = None,
    pages: int | None = None,
    province: str | None = None,
) -> str:
    """A listing page with the parts the province read uses: the province
    counts of page 1, ``navigation`` and the ``search`` it answered."""
    payload: dict[str, Any] = {"offers": offers, "search": {"provinceIds": [province] if province else []}}
    if total is not None:
        payload["overview"] = {"totalElements": total}
    if provinces is not None:
        payload["aggregation"] = {"province": [
            {"value": value, "label": label, "count": count} for value, label, count in provinces
        ]}
    if pages is not None:
        payload["navigation"] = {"self": page or 1, "totalPages": pages}
    quoted = json.dumps(json.dumps(payload, ensure_ascii=False), ensure_ascii=False)
    return f"<html><body><script>window.__INITIAL_PROPS__ = JSON.parse({quoted});</script></body></html>"


_PROVINCES = [("9", "Barcelona", 1), ("33", "Madrid", 3)]


def test_the_listing_is_read_by_province_largest_first(fake_httpcloak) -> None:
    fake_httpcloak.queue(html=_listing_html([_offer(code="n1")], total=4, provinces=_PROVINCES, pages=3))
    fake_httpcloak.queue(html=_listing_html(
        [_offer(code="m1"), _offer(code="m2")], page=1, pages=2, province="33"))
    fake_httpcloak.queue(html=_listing_html([_offer(code="m3")], page=2, pages=2, province="33"))
    # A posting listed in two provinces is kept once.
    fake_httpcloak.queue(html=_listing_html(
        [_offer(code="b1"), _offer(code="m1")], page=1, pages=1, province="9"))

    jobs = InfoJobsSpainScraper("any").fetch()

    assert [j.ats_id for j in jobs] == ["n1", "m1", "m2", "m3", "b1"]
    assert fake_httpcloak.calls == [
        "https://www.infojobs.net/ofertas-trabajo?page=1",
        "https://www.infojobs.net/ofertas-trabajo?provinceIds=33&page=1",
        "https://www.infojobs.net/ofertas-trabajo?provinceIds=33&page=2",
        "https://www.infojobs.net/ofertas-trabajo?provinceIds=9&page=1",
    ]


def test_a_listing_already_on_one_province_is_not_split(fake_httpcloak) -> None:
    fake_httpcloak.queue(html=_listing_html(
        [_offer(code="b1")], total=1, provinces=_PROVINCES, pages=1, province="9"))

    jobs = InfoJobsSpainScraper(
        "any", listing_url="https://www.infojobs.net/ofertas-trabajo?provinceIds=9",
    ).fetch()

    assert [j.ats_id for j in jobs] == ["b1"]
    assert len(fake_httpcloak.calls) == 1


def test_a_page_answered_as_another_is_not_taken_for_it(fake_httpcloak) -> None:
    fake_httpcloak.queue(html=_listing_html([_offer(code="n1")], total=40, provinces=_PROVINCES, pages=2))
    fake_httpcloak.queue(html=_listing_html([_offer(code="m1")], page=1, pages=2, province="33"))
    # Page 2 of Madrid comes back as page 1 again.
    fake_httpcloak.queue(html=_listing_html([_offer(code="m1")], page=1, pages=2, province="33"))

    with pytest.raises(ScraperError, match=r"stopped at Madrid page 2 after 2 of 40 jobs: .*answered as page 1"):
        InfoJobsSpainScraper("any").fetch()


def test_a_page_of_another_province_is_not_taken_for_it(fake_httpcloak) -> None:
    fake_httpcloak.queue(html=_listing_html([_offer(code="n1")], total=40, provinces=_PROVINCES, pages=2))
    fake_httpcloak.queue(html=_listing_html([_offer(code="x1")], page=1, pages=2, province="9"))

    with pytest.raises(ScraperError, match=r"answered for provinces \['9'\]"):
        InfoJobsSpainScraper("any").fetch()


def test_the_browser_reads_a_page_answered_as_another_again(
    fake_httpcloak, cloakbrowser_page,
) -> None:
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=2))
    fake_httpcloak.queue_status(403)
    cloakbrowser_page.answers = {2: [
        (200, _listing_html([_offer(code="p1")], total=2, page=1, pages=2)),
        (200, _listing_html([_offer(code="p2")], total=2, page=2, pages=2)),
    ]}

    jobs = InfoJobsSpainScraper("any").fetch()

    assert [j.ats_id for j in jobs] == ["p1", "p2"]
    assert cloakbrowser_page.fetched == [2, 2]


def _recording_launch(monkeypatch: pytest.MonkeyPatch, page_for) -> list[str | None]:
    """Replace ``cloakbrowser.launch_async``: each launch gets the page
    ``page_for(proxy)`` returns; the proxies launched are recorded."""
    import sys
    from types import SimpleNamespace

    launched: list[str | None] = []

    class Browser:
        def __init__(self, proxy: str | None) -> None:
            self.proxy = proxy

        async def new_page(self) -> _FakePage:
            return page_for(self.proxy)

        async def close(self) -> None:
            pass

    async def launch_async(**kwargs: object) -> Browser:
        proxy = kwargs.get("proxy")
        launched.append(proxy if isinstance(proxy, str) else None)
        return Browser(launched[-1])

    monkeypatch.setitem(sys.modules, "cloakbrowser", SimpleNamespace(launch_async=launch_async))
    return launched


def test_browser_sessions_hand_over_before_imperva_refuses_them(
    fake_httpcloak, cloakbrowser_page, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ats_scrapers.scrapers.infojobs_es as ij

    monkeypatch.setattr(ij, "BROWSER_SESSION_PAGES", 2)
    fake_httpcloak.queue_status(403)
    page = _FakePage({
        n: [(200, _hydration_html([_offer(code=f"p{n}")], total_elements=5))] for n in range(1, 6)
    })
    launched = _recording_launch(monkeypatch, lambda proxy: page)

    jobs = InfoJobsSpainScraper("any", proxies=["http://a:1", None]).fetch()

    assert [j.ats_id for j in jobs] == [f"p{n}" for n in range(1, 6)]
    # Two pages a session, moving over the routes; None is the direct connection.
    assert launched == ["http://a:1", None, "http://a:1"]
    assert fake_httpcloak.proxies == ["http://a:1"]
    assert page.fetched == [1, 2, 3, 4, 5]


def test_a_refused_session_hands_over_to_the_next_route(
    fake_httpcloak, cloakbrowser_page, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_httpcloak.queue_status(403)
    good = {n: [(200, _hydration_html([_offer(code=f"p{n}")], total_elements=4))] for n in range(1, 5)}
    refused_from_3 = _FakePage({**good, 3: [_CAPTCHA], 4: [_CAPTCHA]})
    fresh = _FakePage(dict(good))
    launched = _recording_launch(
        monkeypatch, lambda proxy: refused_from_3 if proxy == "http://a:1" else fresh,
    )

    jobs = InfoJobsSpainScraper("any", proxies=["http://a:1", "http://b:2"]).fetch()

    assert [j.ats_id for j in jobs] == ["p1", "p2", "p3", "p4"]
    assert launched == ["http://a:1", "http://b:2"]
    assert fresh.fetched == [3, 4]


def test_every_route_refusing_a_fresh_session_stops_the_local_browser(
    fake_httpcloak, cloakbrowser_page, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=3))
    fake_httpcloak.queue_status(403)
    refused = _FakePage({2: [_CAPTCHA]})
    launched = _recording_launch(monkeypatch, lambda proxy: refused)

    with pytest.raises(ScraperError, match=r"stopped at page 2 after 1 of 3 jobs: .*captcha"):
        InfoJobsSpainScraper("any", proxies=["http://a:1", "http://b:2"]).fetch()

    assert launched == ["http://a:1", "http://b:2"]


# 98 of 100 read is exactly the 2% allowed; 97 is one too few.
@pytest.mark.parametrize(("read", "kept"), [(97, True), (96, False)])
def test_a_stopped_read_is_kept_only_when_it_missed_little(
    fake_httpcloak, caplog: pytest.LogCaptureFixture, read: int, kept: bool,
) -> None:
    fake_httpcloak.queue(html=_listing_html(
        [_offer(code="n1")], total=100, provinces=[("33", "Madrid", 98), ("44", "Soria", 2)], pages=5))
    fake_httpcloak.queue(html=_listing_html(
        [_offer(code=f"m{i}") for i in range(read)], page=1, pages=1, province="33"))
    fake_httpcloak.queue_status(500)

    scraper = InfoJobsSpainScraper("any")
    if not kept:
        with pytest.raises(ScraperError, match=f"stopped at Soria page 1 after {read + 1} of 100 jobs"):
            scraper.fetch()
        return
    with caplog.at_level(logging.WARNING):
        jobs = scraper.fetch()
    assert len(jobs) == 98
    assert "kept 98 jobs, 2 of the 100 on page 1 unread" in caplog.text


@pytest.mark.parametrize(("read", "kept"), [(97, True), (96, False)])
def test_provinces_that_add_up_short_of_the_total_are_checked(
    fake_httpcloak, caplog: pytest.LogCaptureFixture, read: int, kept: bool,
) -> None:
    fake_httpcloak.queue(html=_listing_html(
        [_offer(code="n1")], total=100, provinces=[("33", "Madrid", 98), ("44", "Soria", 2)], pages=5))
    fake_httpcloak.queue(html=_listing_html(
        [_offer(code=f"m{i}") for i in range(read)], page=1, pages=1, province="33"))
    fake_httpcloak.queue(html=_listing_html([], page=1, pages=1, province="44"))

    scraper = InfoJobsSpainScraper("any")
    if not kept:
        with pytest.raises(ScraperError, match=f"the provinces add up to {read + 1} of 100 jobs"):
            scraper.fetch()
        return
    with caplog.at_level(logging.WARNING):
        assert len(scraper.fetch()) == 98
    assert "2 of the 100 on page 1 unread" in caplog.text


def test_running_out_of_pages_with_provinces_left_is_a_stopped_read(fake_httpcloak) -> None:
    fake_httpcloak.queue(html=_listing_html([_offer(code="n1")], total=4, provinces=_PROVINCES, pages=3))
    fake_httpcloak.queue(html=_listing_html(
        [_offer(code="m1"), _offer(code="m2")], page=1, pages=2, province="33"))

    with pytest.raises(ScraperError, match=r"stopped at Madrid page 2 after 3 of 4 jobs: .*max_pages \(2\)"):
        InfoJobsSpainScraper("any", max_pages=2).fetch()


def test_a_session_that_reads_resets_the_count_of_idle_ones(
    fake_httpcloak, cloakbrowser_page, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ats_scrapers.scrapers.infojobs_es as ij

    monkeypatch.setattr(ij, "BROWSER_SESSION_PAGES", 2)
    fake_httpcloak.queue_status(403)
    good = {n: [(200, _hydration_html([_offer(code=f"p{n}")], total_elements=4))] for n in range(1, 5)}
    sessions: list[str] = []

    def page_for(proxy: str | None) -> _FakePage:
        # Route a refuses every session; b reads its two pages each time.
        sessions.append(proxy or "direct")
        if proxy == "http://a:1":
            return _FakePage({n: [_CAPTCHA] for n in range(1, 5)})
        return _FakePage(dict(good))

    _recording_launch(monkeypatch, page_for)

    jobs = InfoJobsSpainScraper("any", proxies=["http://a:1", "http://b:2"]).fetch()

    assert [j.ats_id for j in jobs] == ["p1", "p2", "p3", "p4"]
    assert sessions == ["http://a:1", "http://b:2", "http://a:1", "http://b:2"]


# --- routes -----------------------------------------------------------------


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The scraper's pauses, the empty ones left out."""
    import ats_scrapers.scrapers.infojobs_es as ij

    waited: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float, *args: object) -> None:
        if delay:
            waited.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(ij.asyncio, "sleep", sleep)
    return waited


@pytest.fixture
def three_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    import ats_scrapers.scrapers.infojobs_es as ij

    monkeypatch.setattr(ij, "MAX_RETRIES", 3)
    monkeypatch.setattr(ij, "RETRY_BASE_DELAY", 1.5)


@pytest.mark.parametrize(
    ("status", "html"),
    [(403, ""), (429, ""), (503, ""), (200, "<html>No podemos identificar tu navegador</html>")],
    ids=["403", "429", "server-error", "captcha-page"],
)
def test_a_refused_plain_page_moves_to_the_next_route_at_once(
    fake_httpcloak, sleeps, three_attempts, status: int, html: str,
) -> None:
    fake_httpcloak.queue(status=status, html=html)
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=2))
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p2")], total_elements=2))

    jobs = InfoJobsSpainScraper("any", proxies=["http://a:1", "http://b:2"]).fetch()

    assert [j.ats_id for j in jobs] == ["p1", "p2"]
    # The next page stays on the route that answered.
    assert fake_httpcloak.proxies == ["http://a:1", "http://b:2", "http://b:2"]
    assert sleeps == []


def test_a_plain_request_without_an_answer_moves_to_the_next_route(
    fake_httpcloak, sleeps, three_attempts, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    httpcloak = sys.modules["httpcloak"]
    answer = httpcloak.get

    def cut_on_a(url: str, timeout: float = 30.0, proxy: str | None = None):
        if proxy == "http://a:1":
            fake_httpcloak.proxies.append(proxy)
            raise RuntimeError("dial tcp: i/o timeout")
        return answer(url, timeout=timeout, proxy=proxy)

    monkeypatch.setattr(httpcloak, "get", cut_on_a)
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=1))

    jobs = InfoJobsSpainScraper("any", proxies=["http://a:1", "http://b:2"]).fetch()

    assert [j.ats_id for j in jobs] == ["p1"]
    assert fake_httpcloak.proxies == ["http://a:1", "http://b:2"]
    assert sleeps == []


def test_a_single_route_moves_on_to_the_retry_routes(
    fake_httpcloak, sleeps, three_attempts,
) -> None:
    fake_httpcloak.queue_status(429)
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=1))
    scraper = InfoJobsSpainScraper("any", proxy="http://a:1")
    scraper.retry_routes = ["http://a:1", "http://b:2"]

    assert [j.ats_id for j in scraper.fetch()] == ["p1"]
    assert fake_httpcloak.proxies == ["http://a:1", "http://b:2"]
    assert sleeps == []


def test_a_single_route_backs_off_before_a_refused_page_is_read_again(
    fake_httpcloak, sleeps, three_attempts,
) -> None:
    fake_httpcloak.queue_status(403)
    fake_httpcloak.queue_status(503)
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=1))

    jobs = InfoJobsSpainScraper("any", proxy="http://a:1").fetch()

    assert [j.ats_id for j in jobs] == ["p1"]
    assert fake_httpcloak.proxies == ["http://a:1"] * 3
    assert sleeps == [1.5, 3.0]


def test_a_refused_browser_page_hands_over_to_the_next_route_without_a_wait(
    fake_httpcloak, cloakbrowser_page, sleeps, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ats_scrapers.scrapers.infojobs_es as ij

    monkeypatch.setattr(ij, "BROWSER_BLOCK_WAITS", BROWSER_BLOCK_WAITS)
    fake_httpcloak.queue_status(403)
    good = {n: [(200, _hydration_html([_offer(code=f"p{n}")], total_elements=2))] for n in (1, 2)}
    # Route a would answer page 2 after a pause.
    refusing = _FakePage({**good, 2: [_CAPTCHA, *good[2]]})
    fresh = _FakePage(dict(good))
    launched = _recording_launch(
        monkeypatch, lambda proxy: refusing if proxy == "http://a:1" else fresh,
    )

    jobs = InfoJobsSpainScraper("any", proxies=["http://a:1", "http://b:2"]).fetch()

    assert [j.ats_id for j in jobs] == ["p1", "p2"]
    assert launched == ["http://a:1", "http://b:2"]
    assert refusing.fetched == [1, 2]
    assert fresh.fetched == [2]
    assert sleeps == []


def test_a_single_route_waits_at_most_a_minute_for_a_refused_browser_page(
    fake_httpcloak, cloakbrowser_page, sleeps, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ats_scrapers.scrapers.infojobs_es as ij

    monkeypatch.setattr(ij, "BROWSER_BLOCK_WAITS", BROWSER_BLOCK_WAITS)
    fake_httpcloak.queue(html=_hydration_html([_offer(code="p1")], total_elements=3))
    fake_httpcloak.queue_status(403)
    cloakbrowser_page.answers = {2: [_CAPTCHA]}

    with pytest.raises(ScraperError, match="captcha"):
        InfoJobsSpainScraper("any", max_pages=10).fetch()

    assert sleeps == list(BROWSER_BLOCK_WAITS)
    assert sleeps and max(sleeps) <= MAX_RETRY_AFTER


# --- changes since ----------------------------------------------------------


_SINCE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def _dated(code: str, published_at: str) -> dict[str, Any]:
    return _offer(code=code, published_at=published_at)


def test_a_read_of_the_changes_ends_after_the_first_page_older_than_the_cut(
    fake_httpcloak,
) -> None:
    fake_httpcloak.queue(html=_listing_html(
        [_dated("n1", "2026-12-14T15:00:00Z"), _dated("n2", "2026-12-14T13:00:00Z")],
        total=40, provinces=_PROVINCES, pages=20,
    ))
    fake_httpcloak.queue(html=_listing_html(
        [_dated("n3", "2026-12-14T12:30:00Z"), _dated("o1", "2026-12-14T11:00:00Z")],
        page=2, pages=20,
    ))
    fake_httpcloak.queue(html=_listing_html(
        [_dated("o2", "2026-12-14T10:00:00Z"), _dated("o3", "2026-12-14T09:00:00Z")],
        page=3, pages=20,
    ))
    scraper = InfoJobsSpainScraper("any", changed_since=_SINCE)

    jobs = scraper.fetch()

    assert [j.ats_id for j in jobs] == ["n1", "n2", "n3", "o1", "o2", "o3"]
    assert scraper.changes_complete
    assert fake_httpcloak.calls == [
        f"https://www.infojobs.net/ofertas-trabajo?page={n}" for n in (1, 2, 3)
    ]


def test_a_read_of_the_changes_that_stops_keeps_what_it_read(fake_httpcloak) -> None:
    fake_httpcloak.queue(html=_listing_html(
        [_dated("n1", "2026-12-14T15:00:00Z")], total=40, pages=20,
    ))
    fake_httpcloak.queue_status(500)
    scraper = InfoJobsSpainScraper("any", changed_since=_SINCE)

    jobs = scraper.fetch()

    assert [j.ats_id for j in jobs] == ["n1"]
    assert not scraper.changes_complete


def test_a_read_of_the_changes_that_reads_nothing_raises(fake_httpcloak) -> None:
    fake_httpcloak.queue_status(403)

    with pytest.raises(ScraperError):
        InfoJobsSpainScraper("any", changed_since=_SINCE).fetch()


def test_a_read_of_the_changes_out_of_pages_before_the_cut_is_incomplete(
    fake_httpcloak,
) -> None:
    for n in (1, 2):
        fake_httpcloak.queue(html=_listing_html(
            [_dated(f"n{n}", "2026-12-14T15:00:00Z")], page=n, pages=20,
        ))
    scraper = InfoJobsSpainScraper("any", changed_since=_SINCE, max_pages=2)

    jobs = scraper.fetch()

    assert [j.ats_id for j in jobs] == ["n1", "n2"]
    assert not scraper.changes_complete


def test_changed_since_needs_a_time_zone() -> None:
    with pytest.raises(ValueError, match="time zone"):
        InfoJobsSpainScraper("any", changed_since=datetime(2026, 12, 14, 12, 0))


def test_a_direct_retry_route_stays_beside_an_unset_proxy() -> None:
    scraper = InfoJobsSpainScraper("infojobs_es")
    scraper.retry_routes = ["", "http://b.test:1"]

    assert scraper._failover_routes() == [None, "", "http://b.test:1"]


def test_only_browser_sessions_skip_local_routes(monkeypatch) -> None:
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "local:2001:db8::1")
    scraper = InfoJobsSpainScraper("any")
    scraper.retry_routes = ["local:192.0.2.10", "", "http://b.test:1"]

    assert scraper._browser_routes() == ["", "http://b.test:1"]
    assert scraper._failover_routes() == [None, "local:192.0.2.10", "", "http://b.test:1"]


# --- provinces read in lanes ------------------------------------------------


class _ProvincePage(_FakePage):
    """A browser page answering ``(province, page)`` reads from ``pages``;
    a read of a missing one gets a captcha."""

    def __init__(self, pages: dict[tuple[str, int], str]) -> None:
        super().__init__({})
        self.pages = pages
        self.read: list[tuple[str, int]] = []

    async def evaluate(self, script: str, arg: list[object]) -> dict[str, object]:
        from urllib.parse import parse_qs, urlsplit

        query = parse_qs(urlsplit(str(arg[0])).query)
        key = (query["provinceIds"][0], int(query["page"][0]))
        self.read.append(key)
        if key not in self.pages:
            return {"status": _CAPTCHA[0], "body": _CAPTCHA[1]}
        return {"status": 200, "body": self.pages[key]}


_THREE_PROVINCES = [("33", "Madrid", 3), ("9", "Barcelona", 2), ("44", "Soria", 1)]
_PROVINCE_PAGES = {
    ("33", 1): _listing_html([_offer(code="m1"), _offer(code="m2")], page=1, pages=2, province="33"),
    ("33", 2): _listing_html([_offer(code="m3")], page=2, pages=2, province="33"),
    ("9", 1): _listing_html([_offer(code="b1"), _offer(code="b2")], page=1, pages=1, province="9"),
    ("44", 1): _listing_html([_offer(code="s1")], page=1, pages=1, province="44"),
}


def _planned_then_refused(fake_httpcloak) -> None:
    """Page 1 read with its provinces, then every plain request refused."""
    fake_httpcloak.queue(html=_listing_html(
        [_offer(code="n1")], total=7, provinces=_THREE_PROVINCES, pages=1))
    for _ in range(3):
        fake_httpcloak.queue_status(403)


def _lane_browsers(monkeypatch: pytest.MonkeyPatch, page_for) -> dict[str, int]:
    """Like ``_recording_launch``, counting the browsers open at once."""
    import sys
    from types import SimpleNamespace

    from ats_scrapers.scrapers import _cloakbrowser

    count = {"open": 0, "most": 0}

    class Browser:
        def __init__(self, proxy: str | None) -> None:
            self.proxy = proxy

        async def new_page(self) -> _FakePage:
            return page_for(self.proxy)

        async def close(self) -> None:
            count["open"] -= 1

    async def launch_async(**kwargs: object) -> Browser:
        count["open"] += 1
        count["most"] = max(count["most"], count["open"])
        proxy = kwargs.get("proxy")
        return Browser(proxy if isinstance(proxy, str) else None)

    monkeypatch.setattr(_cloakbrowser, "is_enabled", lambda: True)
    monkeypatch.setitem(sys.modules, "cloakbrowser", SimpleNamespace(launch_async=launch_async))
    return count


def test_provinces_are_read_in_browsers_at_once_each_on_its_own_route(
    fake_httpcloak, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _planned_then_refused(fake_httpcloak)
    pages = {"http://a:1": _ProvincePage(_PROVINCE_PAGES), "http://b:2": _ProvincePage(_PROVINCE_PAGES)}
    browsers = _lane_browsers(monkeypatch, lambda proxy: pages[proxy])

    jobs = InfoJobsSpainScraper("any", proxies=["http://a:1", "http://b:2"]).fetch()

    assert sorted(j.ats_id for j in jobs) == ["b1", "b2", "m1", "m2", "m3", "n1", "s1"]
    assert browsers["most"] == 2
    # Madrid, the largest, on one route; the two others on the second.
    assert pages["http://a:1"].read == [("33", 1), ("33", 2)]
    assert pages["http://b:2"].read == [("9", 1), ("44", 1)]


def test_a_refused_lane_leaves_its_provinces_to_the_cloud_browser(
    fake_httpcloak, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _planned_then_refused(fake_httpcloak)
    refused = _ProvincePage({})
    _lane_browsers(
        monkeypatch,
        lambda proxy: _ProvincePage(_PROVINCE_PAGES) if proxy == "http://a:1" else refused,
    )
    cloud = _FakeCloudBrowser(_ProvincePage(_PROVINCE_PAGES))

    jobs = InfoJobsSpainScraper(
        "any", proxies=["http://a:1", "http://b:2"], cloud_browser=cloud,
    ).fetch()

    assert sorted(j.ats_id for j in jobs) == ["b1", "b2", "m1", "m2", "m3", "n1", "s1"]
    assert cloud.page.read == [("9", 1), ("44", 1)]


def test_the_cloud_browser_picks_up_each_province_where_its_lane_stopped(
    fake_httpcloak, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_httpcloak.queue(html=_listing_html(
        [_offer(code="n1")], total=7, provinces=[("33", "Madrid", 3), ("9", "Barcelona", 3)], pages=1))
    for _ in range(3):
        fake_httpcloak.queue_status(403)
    pages = {
        (province, page): _listing_html(
            [_offer(code=f"{province}-{page}")], page=page, pages=3, province=province)
        for province in ("33", "9") for page in (1, 2, 3)
    }
    # Each lane reads the first page of its province, then is refused.
    lane_pages = {
        "http://a:1": _ProvincePage({("33", 1): pages[("33", 1)]}),
        "http://b:2": _ProvincePage({("9", 1): pages[("9", 1)]}),
    }
    _lane_browsers(monkeypatch, lambda proxy: lane_pages[proxy])
    cloud = _FakeCloudBrowser(_ProvincePage(pages))

    jobs = InfoJobsSpainScraper(
        "any", proxies=["http://a:1", "http://b:2"], cloud_browser=cloud,
    ).fetch()

    assert len(jobs) == 7
    assert cloud.page.read == [("33", 2), ("33", 3), ("9", 2), ("9", 3)]


def test_the_pages_of_every_lane_count_against_max_pages(
    fake_httpcloak, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _planned_then_refused(fake_httpcloak)
    pages = {"http://a:1": _ProvincePage(_PROVINCE_PAGES), "http://b:2": _ProvincePage(_PROVINCE_PAGES)}
    _lane_browsers(monkeypatch, lambda proxy: pages[proxy])

    with pytest.raises(ScraperError, match=r"max_pages \(3\)"):
        InfoJobsSpainScraper("any", proxies=["http://a:1", "http://b:2"], max_pages=3).fetch()

    # Page 1 and two lane pages reach the cap; a page in flight then may land.
    assert len(pages["http://a:1"].read) + len(pages["http://b:2"].read) <= 3


def test_provinces_are_shared_out_by_their_counts() -> None:
    from ats_scrapers.scrapers.infojobs_es import _Catalogue, _lanes, _Slice

    counts = {"A": 10, "B": 6, "C": 5, "D": 3, "E": 1}
    state = _Catalogue(
        max_pages=100, planned=True, page=4,
        slices=[_Slice(label, label, count) for label, count in counts.items()],
    )

    lanes = _lanes(state, 2)

    # The province under way stays in the first lane, on its page.
    assert [[piece.label for piece in lane.slices] for lane in lanes] == [["A", "D"], ["B", "C", "E"]]
    assert [lane.page for lane in lanes] == [4, 1]
