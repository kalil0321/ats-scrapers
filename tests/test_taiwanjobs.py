from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import TaiwanJobsScraper
from ats_scrapers.scrapers import taiwanjobs as module
from ats_scrapers.scrapers.base import ScraperRegistry
from tests._fake_site import FakeSite, read

_ROW = {
    "OCCU_DESC": "護理師", "WK_TYPE": "全職", "CJOB_NAME1": "醫療／美容／保健", "CJOB2_COUNT": "170101",
    "JOB_PERSON": "2", "STOP_DATE": "20990104", "JOB_DETAIL": "照護病人\n輪班 & 夜班", "CITYNAME": "台北市中正區",
    "SALARYCD": "月薪", "NT_L": "38000", "NT_U": "-", "COMPNAME": "晶鑽診所", "TRANDATE": "20261104",
}


def test_registry_has_taiwanjobs() -> None:
    assert ScraperRegistry.get(ATSType.TAIWANJOBS) is TaiwanJobsScraper


def _xml(rows: list[dict[str, str]]) -> str:
    cells = "".join(
        "<Data>" + "".join(f"<{tag}（欄位）><![CDATA[{value}]]></{tag}（欄位）>" for tag, value in row.items()) + "</Data>"
        for row in rows
    )
    return f'<?xml version="1.0" encoding="utf-8"?><NewDataSet>{cells}</NewDataSet>'


def _taiwan(number: int, **changes: str) -> dict[str, str]:
    url = f"https://job.taiwanjobs.gov.tw/Internet/jobwanted/JobDetail.aspx?EMPLOYER_ID=8&HIRE_ID={number}"
    return {**_ROW, "URL_QUERY": url, **changes}


def _taiwan_site(codes: list[str], *, hidden: int = 0) -> FakeSite:
    """Taipei holds one posting a job code; the others are empty. ``hidden`` postings show only in the whole city."""

    def answer(_path: str, query: dict[str, str]) -> str:
        if query["city"] != "01":
            return _xml([])
        wanted = query.get("jobno", "")
        found = [number for number, code in enumerate(codes)
                 if code.startswith(wanted) and not (wanted and number < hidden)]
        return _xml([_taiwan(number) for number in found[:int(query["count"])]])

    return FakeSite(answer)


def test_taiwanjobs_splits_a_full_answer_until_it_holds_every_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "CAP", 3)
    codes = ["1701", "1701", "1702", "1702", "1601", "0101"]
    site = _taiwan_site(codes)
    assert len(read(TaiwanJobsScraper(), site)) == len(codes)
    asked = [query.get("jobno") for _, query in site.requests if query["city"] == "01"]
    assert asked[0] is None and "17" in asked and "1702" in asked and "1601" not in asked


def test_taiwanjobs_fails_when_a_split_loses_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "CAP", 3)
    with pytest.raises(ScraperError, match="lost 1 of its 3 rows"):
        read(TaiwanJobsScraper(), _taiwan_site(["1701", "1601", "0101"], hidden=1))


def test_taiwanjobs_fails_when_the_last_split_is_still_full(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "CAP", 3)
    with pytest.raises(ScraperError, match="still holds"):
        read(TaiwanJobsScraper(), _taiwan_site(["1701"] * 3))


def test_taiwanjobs_fields() -> None:
    (key, row), = module._rows(_xml([_taiwan(14788679)])).items()
    job = module._parse(key, row)
    assert job is not None
    assert (job.global_id, job.title, job.company) == ("taiwanjobs:14788679", "護理師", "晶鑽診所")
    assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period) == (38000, None, "TWD", "MONTH")
    assert (job.employment_type, job.country_iso, job.location) == ("FULL_TIME", "TW", "台北市中正區")
    assert job.description == "照護病人\n輪班 & 夜班"
    assert job.application_deadline == datetime(2099, 1, 4, 15, 59, 59, tzinfo=UTC)


@pytest.mark.parametrize("changes", [
    {"COMPNAME": "李小姐"}, {"COMPNAME": ""}, {"OCCU_DESC": ""}, {"STOP_DATE": "20200101"},
], ids=["household", "no employer", "no title", "closed"])
def test_taiwanjobs_leaves_out(changes: dict[str, str]) -> None:
    assert module._parse("1", _taiwan(1, **changes)) is None


@pytest.mark.parametrize(("text", "label", "city"), [
    ("台北市中正區", "台北市中正區", "中正區"), ("台北市不限", "台北市", "台北市"), ("新竹市新竹市", "新竹市", "新竹市"),
])
def test_taiwanjobs_place(text: str, label: str, city: str) -> None:
    place = module._place(text)
    assert place is not None and (place.label, place.city) == (label, city)


def test_taiwanjobs_unpriced_pay_keeps_no_amount() -> None:
    job = module._parse("1", _taiwan(1, SALARYCD="論件計酬"))
    assert job is not None and (job.salary_min, job.salary_currency, job.salary_period) == (None, None, None)
