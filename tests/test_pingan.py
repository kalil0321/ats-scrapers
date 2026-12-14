from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import PingAnScraper
from ats_scrapers.scrapers import pingan as module
from ats_scrapers.scrapers.base import ScraperRegistry

ID_A = "354ADB18425C460F957DE14C52C6064F"
ID_B = "8073B4EFA80F467DB07DB7E4D426B928"


def _row(position: str = ID_A, **fields: object) -> dict:
    return {
        "positionId": position, "positionShowName": "客服业务专家（IT战略方向）", "positionName": "",
        "businessUnitName": "平安金服", "structureShowName": "金服客户服务中心业务管理部",
        "addressName": "上海市", "addressCode": "0/4/10/11",
        "duty": "1. 制定IT战略规划;\n2. 协调跨部门资源", "qualification": "1.具备IT系统相关知识;\n\n\n\n2.英语沟通能力",
        "updatedDate": _days_ago(1), "salary": "",
        **fields,
    }


def _page(*rows: dict, total: int | None = None) -> dict:
    total = len(rows) if total is None else total
    return {"responseCode": "10001", "data": {"list": list(rows), "pageNo": 1, "pageSize": 500, "totalCount": total, "totalPage": 1}}


def _bodies(httpx_mock) -> list[dict]:
    return [json.loads(request.content) for request in httpx_mock.get_requests()]


def test_registry_has_pingan() -> None:
    assert ScraperRegistry.get(ATSType.PINGAN) is PingAnScraper


def test_reads_the_list(httpx_mock) -> None:
    row = _row()
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(row))

    (job,) = PingAnScraper("pingan").fetch()

    assert str(job.url) == f"https://talent.pingan.com/recruit/position.html?positionId={ID_A}"
    assert (job.ats_id, job.title, job.company) == (ID_A, "客服业务专家（IT战略方向）", "Ping An Insurance")
    assert (job.department, job.team) == ("平安金服", "金服客户服务中心业务管理部")
    assert (job.location, job.country_iso, job.language) == ("上海市, CN", "CN", "zh")
    assert job.description == "岗位职责:\n1. 制定IT战略规划;\n2. 协调跨部门资源\n\n岗位要求:\n1.具备IT系统相关知识;\n\n2.英语沟通能力"
    assert job.source_updated_at == datetime.strptime(row["updatedDate"], "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=module._CHINA_TIME,
    )
    (body,) = _bodies(httpx_mock)
    assert (body["tenantId"], body["pageNum"], body["pageSize"], body["keyword"]) == (module.TENANT, 1, 500, "")


@pytest.mark.parametrize(("unit", "company"), [
    ("平安银行", "Ping An Bank"), ("陆控", "Lufax"), ("金融壹账通", "OneConnect"), ("平安产险", "Ping An Insurance"),
    ("", "Ping An Insurance"),
])
def test_listed_units_carry_their_own_names(httpx_mock, unit: str, company: str) -> None:
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(_row(businessUnitName=unit)))

    (job,) = PingAnScraper("pingan").fetch()

    assert job.company == company


def test_hong_kong_is_its_own_country(httpx_mock) -> None:
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(_row(addressName="香港")))

    (job,) = PingAnScraper("pingan").fetch()

    assert job.country_iso == "HK"


def test_reads_every_page(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(module, "PAGE_SIZE", 1)
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(_row(), total=2))
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(_row(ID_B, positionShowName="理赔专员"), total=2))

    jobs = PingAnScraper("pingan").fetch()

    assert [job.title for job in jobs] == ["客服业务专家（IT战略方向）", "理赔专员"]
    assert [body["pageNum"] for body in _bodies(httpx_mock)] == [1, 2]


def test_without_descriptions_the_text_is_left_out(httpx_mock) -> None:
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(_row()))

    (job,) = PingAnScraper("pingan", include_descriptions=False).fetch()

    assert job.description is None


def test_a_reading_short_of_its_total_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(_row(), total=3))

    with pytest.raises(ScraperError, match="announces 3 openings and listed 1"):
        PingAnScraper("pingan").fetch()


def test_an_error_answer_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json={"responseCode": "60002", "responseMsg": "该微官网不存在或已经关闭"})

    with pytest.raises(ScraperError, match="code 60002"):
        PingAnScraper("pingan").fetch()


def test_a_negative_total_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(total=-1))

    with pytest.raises(ScraperError, match="was not a list of openings"):
        PingAnScraper("pingan").fetch()


def test_a_total_beyond_belief_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(_row(), total=module.PAGE_SIZE * module.MAX_PAGES + 1))

    with pytest.raises(ScraperError, match="more than this scraper believes"):
        PingAnScraper("pingan").fetch()


def _days_ago(days: int) -> str:
    moment = datetime.now(UTC).astimezone(module._CHINA_TIME) - timedelta(days=days)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def test_openings_unchanged_for_over_a_year_are_left_out(httpx_mock) -> None:
    rows = [_row(updatedDate=_days_ago(364)), _row(ID_B, updatedDate=_days_ago(366))]
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(*rows), is_reusable=True)

    assert [job.ats_id for job in PingAnScraper("pingan").fetch()] == [ID_A]
    assert [job.ats_id for job in PingAnScraper("pingan", max_age_days=None).fetch()] == [ID_A, ID_B]


def test_an_opening_without_a_date_is_kept_only_without_an_age_limit(httpx_mock) -> None:
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(_row(updatedDate="")), is_reusable=True)

    assert PingAnScraper("pingan").fetch() == []
    assert len(PingAnScraper("pingan", max_age_days=None).fetch()) == 1


def test_rows_without_an_id_or_title_are_skipped(httpx_mock) -> None:
    rows = [_row(), _row(ID_B, positionShowName=" ", positionName=""), _row("x"), "junk"]
    httpx_mock.add_response(url=module.LIST_URL, method="POST", json=_page(*rows, total=1))

    jobs = PingAnScraper("pingan").fetch()

    assert [job.ats_id for job in jobs] == [ID_A]
