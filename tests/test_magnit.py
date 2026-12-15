from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import MagnitScraper
from ats_scrapers.scrapers import magnit as module
from ats_scrapers.scrapers.base import ScraperRegistry
from tests._fake_site import FakeSite, read


def test_registry_has_magnit() -> None:
    assert ScraperRegistry.get(ATSType.MAGNIT) is MagnitScraper


def _magnit_city(number: int, slug: str, region: str = "Москва город", jobs: int = 1) -> dict[str, Any]:
    return {"id": number, "name": slug.title(), "slug": slug, "vacancies_count": jobs, "region_human": region}


def _magnit_row(number: int, **changes: Any) -> dict[str, Any]:
    return {
        "id": f"{number:024x}", "active": True, "name": "Продавец", "responsibilities": ["Выкладка товара"],
        "company_division_format": {"code": "u_doma", "name": "Магнит у дома"}, "salary_from": 35200,
        "salary_to": 46900, "department": "Саблезубый", "address": "Россия, г Москва, ул Малыгина, д 12А",
        "created_at": "2026-12-14T00:00:00.000000Z", "closed_at": None, "intership": False,
        "schedule": [{"name": "5/2"}], "latitude": "55.8830017", "longitude": "37.6933153", **changes,
    }


def _magnit_site(cities: list[dict[str, Any]], rows: list[dict[str, Any]], *, total: int | None = None) -> FakeSite:
    """Two rows a page, every job in the first city, the last one too new for the sitemap."""

    def answer(path: str, query: dict[str, str]) -> Any:
        if path == "/sitemap.xml":
            return "<loc>https://rabota.magnit.ru/sitemaps/sitemap-vacancy-1.xml</loc><loc>https://rabota.magnit.ru/sitemaps/city.xml</loc>"
        if path == "/sitemaps/sitemap-vacancy-1.xml":
            return "".join(f"<loc>https://rabota.magnit.ru/{cities[0]['slug']}/vacancy/{row['id']}</loc>" for row in rows[:-1])
        if path.startswith("/api/v1/vacancy/"):
            return {"success": True, "results": {"active": True, "locality": {"id": cities[0]["id"]}}}
        listed = {"/api/v1/locality": cities, "/api/v1/vacancy": rows}.get(path)
        if listed is None:
            return None
        last = 2 * int(query["page"])
        return {"success": True, "results": listed[last - 2:last],
                "meta": {"total": total if total and path == "/api/v1/vacancy" else len(listed)}}

    return FakeSite(answer)


@pytest.fixture
def _magnit_pages_of_two(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "PAGE_SIZE", 2)


@pytest.mark.usefixtures("_magnit_pages_of_two")
def test_magnit_reads_every_page_of_the_cities_it_may_read() -> None:
    cities = [_magnit_city(1, "moskva", jobs=5), _magnit_city(2, "kerc"), _magnit_city(3, "xerson", "Херсонская обл"),
              _magnit_city(4, "empty", jobs=0)]
    site = _magnit_site(cities, [_magnit_row(number) for number in range(5)])
    jobs = read(MagnitScraper(), site)
    assert sorted(job.ats_id for job in jobs) == [f"{number:024x}" for number in range(5)]
    assert {str(job.url).split("/")[3] for job in jobs} == {"moskva"}
    assert [query["locality_id[]"] for path, query in site.requests if path == "/api/v1/vacancy"] == ["1"] * 3
    assert [path for path, _ in site.requests if path.startswith("/api/v1/vacancy/")] == [f"/api/v1/vacancy/{4:024x}"]


@pytest.mark.usefixtures("_magnit_pages_of_two")
def test_magnit_fails_on_a_partial_read() -> None:
    with pytest.raises(ScraperError, match="3 of 5 jobs"):
        read(MagnitScraper(), _magnit_site([_magnit_city(1, "moskva", jobs=5)], [_magnit_row(n) for n in range(3)], total=5))


def test_magnit_batches_hold_few_cities_and_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "CITIES_AT_ONCE", 2)
    monkeypatch.setattr(module, "JOBS_AT_ONCE", 10)
    cities = [_magnit_city(n, str(n), jobs=jobs) for n, jobs in enumerate([12, 6, 5, 1, 1])]
    assert [[city["id"] for city in batch] for batch in module._batches(cities)] == [[0], [1], [2, 3], [4]]


def test_magnit_fields() -> None:
    job = module._parse(_magnit_row(1), _magnit_city(1, "moskva"))
    assert job is not None
    assert (job.title, job.company, job.country_iso, job.department) == ("Продавец", "Magnit", "RU", "Магнит у дома")
    assert str(job.url) == f"https://rabota.magnit.ru/moskva/vacancy/{1:024x}"
    assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period) == (35200, 46900, "RUB", "MONTH")
    assert job.description == "- Выкладка товара\nГрафик: 5/2"
    assert job.posted_at == datetime(2026, 12, 14, tzinfo=UTC)
    assert (job.lat, job.lon) == (55.8830017, 37.6933153)


@pytest.mark.parametrize(("name", "region", "label", "kept"), [
    ("Москва", "Москва город", "Москва", "Москва город"),
    ("Томск", "Томская область", "Томск, Томская область", "Томская область"),
    ("Ишимбай", "Башкортостан республика, Ишимбайский район", "Ишимбай, Башкортостан республика", "Башкортостан республика"),
])
def test_magnit_place(name: str, region: str, label: str, kept: str) -> None:
    job = module._parse(_magnit_row(1), {**_magnit_city(1, "city", region), "name": name})
    assert job is not None and job.locations is not None
    assert (job.locations[0].label, job.locations[0].city, job.locations[0].region) == (label, name, kept)


@pytest.mark.parametrize("pay", [(None, None), (50000, 40000)], ids=["none", "reversed"])
def test_magnit_unpriced_job_keeps_no_currency(pay: tuple[int | None, int | None]) -> None:
    job = module._parse(_magnit_row(1, salary_from=pay[0], salary_to=pay[1]), _magnit_city(1, "moskva"))
    assert job is not None
    assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period) == (None, None, None, None)


@pytest.mark.parametrize("changes", [
    {"name": " "}, {"active": False}, {"closed_at": "2026-12-14T00:00:00Z"},
    {"address": "Республика Крым, г Ялта, ул Кирова, д 1"}, {"address": "Крым Респ, Ялта г"}, {"address": "Донецкая Народная Респ, г Донецк"},
    {"address": "Запорожская обл, г Мелитополь"}, {"address": "г Севастополь, ул Ленина, д 1"},
])
def test_magnit_leaves_out(changes: dict[str, Any]) -> None:
    assert module._parse(_magnit_row(1, **changes), _magnit_city(1, "moskva")) is None


@pytest.mark.parametrize("address", [
    "Краснодарский край, г Крымск, ул Синева, д 1", "Россия, г Москва, ул Запорожская, д 3",
    "Ростовская обл, г Донецк, ул Ленина, д 2", "Россия, г Москва, ул Херсонская, д 4",
    "Ростовская обл, Мясниковский р-н, хутор Красный Крым, ул Туманяна, д 53", "г Самара, ул Севастополь, д 1",
])
def test_magnit_keeps_russian_places_with_a_similar_name(address: str) -> None:
    assert module._parse(_magnit_row(1, address=address), _magnit_city(1, "moskva")) is not None


def test_magnit_skips_a_job_whose_city_is_unknown() -> None:
    assert module._parse(_magnit_row(1), None) is None
