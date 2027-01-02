from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.fetch import Fetcher
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import WinTalentScraper
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.scrapers.wintalent import LEGACY_RECRUIT_TYPES, LISTING_PASSES

HOST = "dfmc.hotjob.cn"
SUITE = "SU61d501d92f9d24431f65f608"
PORTAL = f"https://{HOST}/{SUITE}"
CONFIG_URL = f"https://{HOST}/wecruit/suite/config/{SUITE}"
LIST_URL = f"https://{HOST}/wecruit/positionInfo/listPosition/{SUITE}"
DETAIL_URL = (
    f"https://{HOST}/wecruit/positionInfo/listPositionDetail/{SUITE}"
)
LEGACY_PORTAL = "https://www.hotjob.cn/wt/caict"
LEGACY_LIST_URL = (
    f"{LEGACY_PORTAL}/web/index/"
    "webPosition210!getPostListByConditionShowPic"
)
# Other addresses a scraper may read through.
ROUTES = ["http://b.test:1", "http://c.test:1"]


@pytest.fixture(autouse=True)
def stable_cache_buster(monkeypatch) -> None:
    # Only the scraper's own cache-buster: ``time.time_ns`` itself stays as
    # it is for everything else in the process.
    monkeypatch.setattr(
        "ats_scrapers.scrapers.wintalent._new_cache_bust",
        lambda: "123",
    )


@pytest.fixture(autouse=True)
def listing_waits(monkeypatch) -> list[float]:
    # Every wait is recorded, not slept.
    waits: list[float] = []

    async def record_wait(delay: float, *args, **kwargs):
        waits.append(delay)

    monkeypatch.setattr(asyncio, "sleep", record_wait)
    return waits


def _routed(scraper: WinTalentScraper, monkeypatch) -> list[Fetcher]:
    """The fetchers ``scraper`` makes, so a test reads the address each of
    its requests goes out through."""
    fetchers: list[Fetcher] = []
    make = scraper.make_fetcher

    def recorded(**overrides):
        fetchers.append(make(**overrides))
        return fetchers[-1]

    monkeypatch.setattr(scraper, "make_fetcher", recorded)
    return fetchers


def _payload(data: dict[str, object], *, state: object = "200") -> dict:
    return {"state": state, "type": "success", "data": data}


def _config(*recruit_types: str, names: dict[str, str] | None = None) -> dict:
    return _payload(
        {
            "companyName": "东风汽车集团有限公司",
            "suiteName": "东风汽车招聘微官网",
            "webSiteLanguage": ["zh-CN"],
            "recruitTypeNameMap": {
                f"{recruit_type}_cn": (names or {}).get(
                    recruit_type, f"type {recruit_type}"
                )
                for recruit_type in recruit_types
            },
        }
    )


def _item(
    post_id: str,
    *,
    title: str = "后端工程师",
    location: str = "武汉市",
    company: str = "东风汽车集团股份有限公司",
) -> dict[str, object]:
    return {
        "postId": post_id,
        "postName": title,
        "company": company,
        "workPlaceStr": location,
        "workTypeStr": "全职",
        "postCode": "DFMC020918",
        "externalKey": "493801",
        "postTypeName": "技术类",
        "orgCode": "0/30",
        "projectId": 0,
        "projectName": "日常招聘",
        "educationStr": "本科及以上",
        "publishFirstDate": "2026-07-15 10:59:55",
        "publishDate": "2026-07-16 11:00:00",
    }


def _page(
    items: list[dict[str, object]],
    *,
    page: int = 1,
    total: int | None = None,
    total_pages: int = 1,
    page_size: int = 50,
) -> dict:
    return _payload(
        {
            "pageForm": {
                "currentPage": page,
                "pageSize": page_size,
                "pageData": items,
                "dataCount": len(items) if total is None else total,
                "totalPage": total_pages,
            },
            "positonNum": len(items) if total is None else total,
        }
    )


def _list_url(
    recruit_type: str,
    page: int = 1,
    page_size: int = 50,
) -> str:
    return (
        f"{LIST_URL}?recruitType={recruit_type}&currentPage={page}"
        f"&pageSize={page_size}&_=123-{recruit_type}-{page}"
    )


def _legacy_html(
    rows: list[tuple[str, str, str, str, str]],
    *,
    total: int | None = None,
    company: str = "中国信通院招聘官网",
    recruit_type: str = "",
) -> str:
    rendered = "".join(
        f"""
        <tr>
          <td><a title="{title}" href="/wt/caict/web/index/webPosition210!getOnePosition?postIdEnc={post_id}&amp;recruitType={recruit_type}&amp;brandCode=1">{title}</a></td>
          <td>{department}</td>
          <td>1</td>
          <td>{location}</td>
          <td>{posted}</td>
        </tr>
        """
        for post_id, title, department, location, posted in rows
    )
    count = len(rows) if total is None else total
    return f"""
      <html>
        <head><title>{company}</title></head>
        <body>
          <table>
            <tr>
              <th>职位名称</th><th>所属机构</th><th>招聘人数</th>
              <th>工作地点</th><th>发布时间</th>
            </tr>
            {rendered}
          </table>
          <div>当前页面: 1/1 共 {count} 条记录</div>
        </body>
      </html>
    """


def _legacy_list_url(page: int = 1, size: int = 1000, recruit_type: str | None = None) -> str:
    url = f"{LEGACY_LIST_URL}?pc.currentPage={page}&pc.rowSize={size}"
    return url if recruit_type is None else f"{url}&recruitType={recruit_type}"


def _mock_legacy_types(httpx_mock, totals: dict[str, int] | None = None) -> None:
    """The one-row probe of each recruit type: ``totals`` by type, zero for the others."""
    for recruit_type in LEGACY_RECRUIT_TYPES:
        total = (totals or {}).get(recruit_type, 0)
        httpx_mock.add_response(
            url=_legacy_list_url(size=1, recruit_type=recruit_type),
            text=_legacy_html([], total=total),
        )


LEGACY_ROW = ("c3e9b1bc3e10c241", "综合管理专员", "无线电研究中心", "北京市", "2026-07-29")
LEGACY_JOB_PAGE = """
  <html><body>
    <div class="position_content">
      <div class="position_content_title">工作内容/职位描述：</div>
      <p>1、负责综合管理工作。<br>2、协助部门日常运营。</p>
      <div class="position_content_title2">任职要求：</div>
      <p>1、本科及以上学历。</p>
      <div class="buttons_div"><a class="button1">立即申请</a></div>
    </div>
  </body></html>
"""
LEGACY_CLOSED_PAGE = "<html><body><div>操作提示</div><div>该职位招聘已经关闭，请关注其他职位，谢谢!</div></body></html>"


def test_registry_resolves_wintalent() -> None:
    assert ScraperRegistry.get(ATSType.WINTALENT) is WinTalentScraper


def test_fetches_modern_jobs_with_structured_fields(httpx_mock) -> None:
    post_id = "67b2a2c11eb80555b7a39fb9"
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2"),
        json=_page([_item(post_id)]),
    )

    job = WinTalentScraper(PORTAL, include_descriptions=False).fetch()[0]

    assert job.ats_type is ATSType.WINTALENT
    assert job.ats_id == post_id
    assert job.title == "后端工程师"
    assert job.company == "东风汽车集团股份有限公司"
    assert str(job.url) == (
        f"{PORTAL}/mc/detail?postId={post_id}&recruitType=2"
    )
    assert job.location == "武汉市"
    assert job.country_iso == "CN"
    assert job.region == "Asia"
    assert job.employment_type == "FULL_TIME"
    assert job.commitment == "全职"
    assert job.requisition_id == "DFMC020918"
    assert job.posted_at == datetime(
        2026, 7, 15, 2, 59, 55, tzinfo=UTC
    )
    assert job.fetched_at is not None
    # The portal gives no locale for a listing, and the script of its title
    # does not say what language the listing is in.
    assert job.language is None
    assert job.raw["suite"] == SUITE
    assert job.raw["external_key"] == "493801"
    assert job.raw["education"] == "本科及以上"


def test_every_request_names_a_full_browser(httpx_mock) -> None:
    post_id = "67b2a2c11eb80555b7a39fb9"
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2"),
        json=_page([_item(post_id)]),
    )
    httpx_mock.add_response(
        method="POST",
        url=f"{DETAIL_URL}?postId={post_id}&recruitType=2&_=123",
        json=_payload({"workContent": "构建可靠系统"}),
    )

    WinTalentScraper(PORTAL).fetch()

    agents = {
        request.headers["User-Agent"]
        for request in httpx_mock.get_requests()
    }
    assert agents == {
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/147.0.0.0 Safari/537.36"
    }


def test_fetches_all_recruit_types_and_deduplicates_ids(httpx_mock) -> None:
    shared = _item("67b2a2c11eb80555b7a39fb9")
    second = _item("6a3cd0971d4c30777af06d79")
    httpx_mock.add_response(url=CONFIG_URL, json=_config("1", "12"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("1"),
        json=_page([shared]),
    )
    httpx_mock.add_response(
        method="POST",
        url=_list_url("12"),
        json=_page([shared, second]),
    )

    jobs = WinTalentScraper(PORTAL, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == [
        "67b2a2c11eb80555b7a39fb9",
        "6a3cd0971d4c30777af06d79",
    ]
    assert jobs[1].employment_type == "FULL_TIME"


def test_skips_configured_empty_recruit_type(httpx_mock) -> None:
    job = _item("67b2a2c11eb80555b7a39fb9")
    httpx_mock.add_response(url=CONFIG_URL, json=_config("1", "2"))
    empty = _page([], page=0, total=0, total_pages=0, page_size=0)
    httpx_mock.add_response(method="POST", url=_list_url("1"), json=empty)
    # Page 1 may be another request's answer: live page 2 confirms it.
    httpx_mock.add_response(method="POST", url=_list_url("1", 2), json=empty)
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2"),
        json=_page([job]),
    )

    jobs = WinTalentScraper(PORTAL, include_descriptions=False).fetch()

    assert [item.ats_id for item in jobs] == [
        "67b2a2c11eb80555b7a39fb9"
    ]


@pytest.mark.parametrize(
    ("board_name", "expected"),
    [
        ("实习生招聘", "INTERN"),
        ("Interns", "INTERN"),
        # The same number is another board on other portals.
        ("博士招聘", None),
        ("飞行招聘", None),
    ],
)
def test_job_without_work_type_follows_the_name_of_its_board(
    httpx_mock, board_name, expected
) -> None:
    item = _item("67b2a2c11eb80555b7a39fb9")
    item.pop("workTypeStr")
    httpx_mock.add_response(
        url=CONFIG_URL, json=_config("12", names={"12": board_name})
    )
    httpx_mock.add_response(
        method="POST",
        url=_list_url("12"),
        json=_page([item]),
    )

    job = WinTalentScraper(PORTAL, include_descriptions=False).fetch()[0]

    assert job.employment_type == expected


@pytest.mark.parametrize(
    ("work_type", "title", "category", "expected"),
    [
        # The portal's own work type decides, whatever the title says.
        ("全职", "International Sales Manager", "销售类", "FULL_TIME"),
        ("全职", "合同管理专员", "合同管理类", "FULL_TIME"),
        ("Full time", "Legal Contract Manager", "法务类", "FULL_TIME"),
        ("兼职", "内容运营实习生", "运营类", "PART_TIME"),
        ("实习", "后端工程师", "技术类", "INTERN"),
        ("合同工", "后端工程师", "技术类", "CONTRACT"),
        # A value that names two types gives none.
        ("全职/实习", "后端工程师", "技术类", None),
        # No work type: the title and the job category are not read.
        (None, "内容运营实习生", "实习生", None),
        (None, "Internal Auditor", "审计类", None),
        (None, "合同管理专员", "合同管理类", None),
    ],
)
def test_employment_type_comes_from_the_work_type_field_only(
    httpx_mock, work_type, title, category, expected
) -> None:
    item = _item("67b2a2c11eb80555b7a39fb9", title=title)
    item["postTypeName"] = category
    if work_type is None:
        item.pop("workTypeStr")
    else:
        item["workTypeStr"] = work_type
    httpx_mock.add_response(url=CONFIG_URL, json=_config("1"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("1"),
        json=_page([item]),
    )

    job = WinTalentScraper(PORTAL, include_descriptions=False).fetch()[0]

    assert job.employment_type == expected
    assert job.commitment == work_type


@pytest.mark.parametrize(
    ("place", "expected"),
    [
        ("深圳市-南山区", ("CN", "Asia")),
        ("北京市、上海市", ("CN", "Asia")),
        ("上海", ("CN", "Asia")),
        ("广东省", ("CN", "Asia")),
        ("香港", ("HK", "Asia")),
        ("台北市", ("TW", "Asia")),
        # A place that is not a name of the region picker gives no country,
        # whatever suffix it ends with.
        ("日本大阪市", (None, None)),
        ("美国加州湾区", (None, None)),
        ("印度尼西亚", (None, None)),
        ("全部地区", (None, None)),
        ("其他国家/地区", (None, None)),
        # Places in two countries, or one place that is not known.
        ("香港、深圳", (None, None)),
        ("香港、深圳市", (None, None)),
        ("香港、新加坡", (None, None)),
        ("长春市、墨西哥", (None, None)),
    ],
)
def test_country_is_read_from_the_region_picker_names_only(
    httpx_mock, place, expected
) -> None:
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2"),
        json=_page([_item("67b2a2c11eb80555b7a39fb9", location=place)]),
    )

    job = WinTalentScraper(PORTAL, include_descriptions=False).fetch()[0]

    assert (job.country_iso, job.region) == expected


def test_fetches_modern_description(httpx_mock) -> None:
    post_id = "67b2a2c11eb80555b7a39fb9"
    httpx_mock.add_response(url=CONFIG_URL, json=_config("12"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("12"),
        json=_page([_item(post_id)]),
    )
    scraper = WinTalentScraper(PORTAL, include_descriptions=False)
    job = scraper.fetch()[0]
    httpx_mock.add_response(
        method="POST",
        url=(
            f"{DETAIL_URL}?postId={post_id}&recruitType=12&_=123"
        ),
        json=_payload(
            {
                "workContent": "<p>根据岗位安排</p>",
                "serviceCondition": "1、认真负责；\n2、沟通良好。",
            }
        ),
    )

    assert scraper.get_description(job) == (
        "工作内容\n根据岗位安排\n\n"
        "任职要求\n1、认真负责；\n2、沟通良好。"
    )


def test_default_fetch_hydrates_descriptions(httpx_mock) -> None:
    post_id = "67b2a2c11eb80555b7a39fb9"
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2"),
        json=_page([_item(post_id)]),
    )
    httpx_mock.add_response(
        method="POST",
        url=(
            f"{DETAIL_URL}?postId={post_id}&recruitType=2&_=123"
        ),
        json=_payload(
            {
                "workContent": "构建可靠系统",
                "serviceCondition": "熟悉 Python",
            }
        ),
    )

    job = WinTalentScraper(PORTAL).fetch()[0]

    assert job.description == (
        "工作内容\n构建可靠系统\n\n任职要求\n熟悉 Python"
    )


def test_modern_pagination_is_complete(httpx_mock) -> None:
    first = _item("67b2a2c11eb80555b7a39fb9")
    second = _item("6a3cd0971d4c30777af06d79")
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2", 1),
        json=_page(
            [first],
            page=1,
            total=2,
            total_pages=2,
            page_size=1,
        ),
    )
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2", 2, page_size=1),
        json=_page(
            [second],
            page=2,
            total=2,
            total_pages=2,
            page_size=1,
        ),
    )

    jobs = WinTalentScraper(PORTAL, include_descriptions=False).fetch()

    assert len(jobs) == 2


def test_jobs_already_listed_under_an_earlier_recruit_type_do_not_stop_paging(
    httpx_mock,
) -> None:
    first = _item("67b2a2c11eb80555b7a39fb9")
    second = _item("6a3cd0971d4c30777af06d79")
    third = _item("6a3cd0971d4c30777af06d80")
    httpx_mock.add_response(url=CONFIG_URL, json=_config("1", "2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("1"),
        json=_page([first, second]),
    )
    # The first page of type 2 holds only jobs of type 1: a valid page.
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2", 1),
        json=_page(
            [first, second], page=1, total=3, total_pages=2, page_size=2
        ),
    )
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2", 2, page_size=2),
        json=_page([third], page=2, total=3, total_pages=2, page_size=2),
    )

    jobs = WinTalentScraper(PORTAL, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == [
        "67b2a2c11eb80555b7a39fb9",
        "6a3cd0971d4c30777af06d79",
        "6a3cd0971d4c30777af06d80",
    ]


@pytest.mark.parametrize(
    ("second_page_ids", "error"),
    [
        # The same page twice: nothing new.
        (
            ["67b2a2c11eb80555b7a39fb9", "6a3cd0971d4c30777af06d79"],
            "repeated page 2 without new job IDs",
        ),
        # Four rows received, three distinct jobs for four advertised.
        (
            ["6a3cd0971d4c30777af06d79", "6a3cd0971d4c30777af06d80"],
            "expected 4 jobs, received 3 distinct ones",
        ),
    ],
)
def test_modern_repeated_rows_fail_closed(
    httpx_mock, second_page_ids, error
) -> None:
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2", 1),
        json=_page(
            [
                _item("67b2a2c11eb80555b7a39fb9"),
                _item("6a3cd0971d4c30777af06d79"),
            ],
            page=1,
            total=4,
            total_pages=2,
            page_size=2,
        ),
        is_reusable=True,
    )
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2", 2, page_size=2),
        json=_page(
            [_item(post_id) for post_id in second_page_ids],
            page=2,
            total=4,
            total_pages=2,
            page_size=2,
        ),
        is_reusable=True,
    )

    scraper = WinTalentScraper(PORTAL, include_descriptions=False)
    scraper.retry_routes = ROUTES

    with pytest.raises(ScraperError, match=rf"{error} \(read {LISTING_PASSES} times\)"):
        scraper.fetch()

    assert len(httpx_mock.get_requests(url=_list_url("2", 1))) == (
        LISTING_PASSES
    )


def test_unreadable_description_keeps_the_job_and_logs_why(
    httpx_mock, caplog
) -> None:
    post_id = "67b2a2c11eb80555b7a39fb9"
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2"),
        json=_page([_item(post_id)]),
    )
    httpx_mock.add_response(
        method="POST",
        url=f"{DETAIL_URL}?postId={post_id}&recruitType=2&_=123",
        json={"state": "500", "type": "error", "msg": "职位不存在"},
    )

    with caplog.at_level("WARNING", logger="ats_scrapers.scrapers.wintalent"):
        job = WinTalentScraper(PORTAL).fetch()[0]

    assert job.description is None
    assert f"postId={post_id}" in caplog.text
    assert "state='500'" in caplog.text


def test_posting_closed_on_its_own_page_is_dropped(httpx_mock) -> None:
    open_id = "67b2a2c11eb80555b7a39fb9"
    closed_id = "6a3cd0971d4c30777af06d79"
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2"),
        json=_page([_item(open_id), _item(closed_id)]),
    )
    httpx_mock.add_response(
        method="POST",
        url=f"{DETAIL_URL}?postId={open_id}&recruitType=2&_=123",
        json=_payload({"workContent": "负责后端开发", "serviceCondition": ""}),
    )
    httpx_mock.add_response(
        method="POST",
        url=f"{DETAIL_URL}?postId={closed_id}&recruitType=2&_=123",
        json={
            "msg": "该职位招聘已经关闭，请关注其他职位，谢谢!",
            "state": "1017",
            "type": "warning",
        },
    )

    scraper = WinTalentScraper(PORTAL)
    jobs = scraper.fetch()

    assert [job.ats_id for job in jobs] == [open_id]

    # Asked for the description of the closed posting alone: nothing.
    listed = WinTalentScraper(PORTAL, include_descriptions=False)
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2"),
        json=_page([_item(closed_id)]),
    )
    closed_job = listed.fetch()[0]
    httpx_mock.add_response(
        method="POST",
        url=f"{DETAIL_URL}?postId={closed_id}&recruitType=2&_=123",
        json={"msg": "closed", "state": "1017", "type": "warning"},
    )
    assert listed.get_description(closed_job) is None


def test_description_lookup_on_a_job_without_raw_data_returns_nothing() -> None:
    from ats_scrapers.models import Job

    job = Job(
        url=f"{PORTAL}/mc/detail?postId=67b2a2c11eb80555b7a39fb9&recruitType=2",
        title="后端工程师",
        company="东风汽车集团有限公司",
        ats_type=ATSType.WINTALENT,
        ats_id="67b2a2c11eb80555b7a39fb9",
        raw=None,
    )

    assert WinTalentScraper(PORTAL).get_description(job) is None


def test_modern_total_mismatch_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2"),
        json=_page(
            [_item("67b2a2c11eb80555b7a39fb9")],
            total=2,
        ),
        is_reusable=True,
    )

    with pytest.raises(ScraperError, match="expected 2 jobs"):
        WinTalentScraper(PORTAL, include_descriptions=False).fetch()


def test_modern_metadata_change_fails_closed(
    httpx_mock, listing_waits
) -> None:
    layout = {"total": 3, "total_pages": 3, "page_size": 1}
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2", 1),
        json=_page([_item("67b2a2c11eb80555b7a39fb9")], page=1, **layout),
        is_reusable=True,
    )
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2", 2, page_size=1),
        json=_page([_item("6a3cd0971d4c30777af06d79")], page=2, **layout),
        is_reusable=True,
    )
    httpx_mock.add_response(
        method="POST",
        url=_list_url("2", 3, page_size=1),
        json=_page(
            [_item("6af2c1651a94d530979396c6")],
            page=3,
            total=4,
            total_pages=4,
            page_size=1,
        ),
        is_reusable=True,
    )

    scraper = WinTalentScraper(PORTAL, include_descriptions=False)
    scraper.retry_routes = ROUTES

    with pytest.raises(
        ScraperError,
        match=(
            r"metadata changed while fetching: page 1 reported 3 jobs on 3 "
            rf"pages, page 3 4 on 4 \(read {LISTING_PASSES} times\)"
        ),
    ):
        scraper.fetch()

    assert listing_waits == []


def _add_list_page(
    httpx_mock,
    recruit_type: str,
    page: int,
    post_ids: list[str],
    *,
    total: int,
    total_pages: int,
    page_size: int,
) -> None:
    httpx_mock.add_response(
        method="POST",
        url=(
            _list_url(recruit_type, page, page_size=page_size)
            if page > 1
            else _list_url(recruit_type, 1)
        ),
        json=_page(
            [_item(post_id) for post_id in post_ids],
            page=page,
            total=total,
            total_pages=total_pages,
            page_size=page_size,
        ),
    )


A, X, B, C, D = (
    "6afbc5af80d178ea73ae261d",
    "6b0e296b5879509132995145",
    "6af4296380d178ea73a8b975",
    "6af2c1651a94d530979396c6",
    "6aec252dd280e980fa99d12c",
)


def _add_live_page_2(httpx_mock, page_size: int, post_ids: list[str], **kwargs) -> None:
    """Page 2 of recruit type 1 at ``page_size`` rows, in a live list of
    jobs A, X, B, C, D."""
    httpx_mock.add_response(
        method="POST",
        url=_list_url("1", 2, page_size=page_size),
        json=_page(
            [_item(post_id) for post_id in post_ids],
            page=2,
            total=5,
            total_pages=-(-5 // page_size),
            page_size=page_size,
        ),
        **kwargs,
    )


def _add_live_list(httpx_mock) -> None:
    _add_live_page_2(httpx_mock, 2, [B, C], is_reusable=True)
    _add_live_page_2(httpx_mock, 50, [])
    _add_live_page_2(httpx_mock, 3, [C, D])
    _add_live_page_2(httpx_mock, 1, [X])


def _add_job_page(httpx_mock, post_id: str, *, closed: bool = False) -> None:
    httpx_mock.add_response(
        method="POST",
        url=f"{DETAIL_URL}?postId={post_id}&recruitType=1&_=123",
        json=(
            {"msg": "closed", "state": "1017", "type": "warning"}
            if closed
            else _payload({"workContent": "负责后端开发", "serviceCondition": ""})
        ),
    )


def test_a_first_page_cached_from_another_search_is_read_past(
    httpx_mock, caplog, listing_waits
) -> None:
    other = "67b2a2c11eb80555b7a39fb9"
    httpx_mock.add_response(url=CONFIG_URL, json=_config("1", "2"))
    # Page 1 is a visitor's search the portal cached: 3 jobs, 2 a page.
    _add_list_page(
        httpx_mock, "1", 1, [A, B], total=3, total_pages=2, page_size=2
    )
    # Live, the list is A, X, B, C, D: page 2 of 3 rows holds C and D,
    # of 2 rows B and C, of 1 row X. Row 1, A, is the job of the cached
    # page that no live page lists, open on its own page.
    _add_live_list(httpx_mock)
    _add_job_page(httpx_mock, A)
    httpx_mock.add_response(
        method="POST", url=_list_url("2"), json=_page([_item(other)])
    )

    with caplog.at_level("WARNING", logger="ats_scrapers.scrapers.wintalent"):
        jobs = WinTalentScraper(PORTAL, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == [A, X, B, C, D, other]
    assert "page 1 reported 3 jobs on 2 pages, page 2 5 on 3: reading past page 1" in caplog.text
    assert listing_waits == []


def test_a_cached_first_page_without_the_first_row_fails_closed(
    httpx_mock, listing_waits
) -> None:
    httpx_mock.add_response(url=CONFIG_URL, json=_config("1"))
    # The search left out row 1: no live page can give it.
    _add_list_page(
        httpx_mock, "1", 1, [B, C], total=3, total_pages=2, page_size=2
    )
    _add_live_list(httpx_mock)

    with pytest.raises(ScraperError, match="read 4 of 5 jobs past its cached page 1"):
        WinTalentScraper(PORTAL, include_descriptions=False).fetch()

    assert listing_waits == []


def test_a_job_of_a_cached_first_page_closed_since_is_not_row_1(
    httpx_mock, listing_waits
) -> None:
    old = "67b2a2c11eb80555b7a39fb9"
    httpx_mock.add_response(url=CONFIG_URL, json=_config("1"))
    # Cached before A was posted, with a job closed since.
    _add_list_page(
        httpx_mock, "1", 1, [old, B], total=3, total_pages=2, page_size=2
    )
    _add_live_list(httpx_mock)
    _add_job_page(httpx_mock, old, closed=True)

    with pytest.raises(ScraperError, match="read 4 of 5 jobs past its cached page 1"):
        WinTalentScraper(PORTAL, include_descriptions=False).fetch()

    assert listing_waits == []


def test_one_page_at_another_page_size_is_confirmed_by_page_2(httpx_mock) -> None:
    httpx_mock.add_response(url=CONFIG_URL, json=_config("1"))
    _add_list_page(httpx_mock, "1", 1, [A, B], total=2, total_pages=1, page_size=12)
    httpx_mock.add_response(
        method="POST",
        url=_list_url("1", 2, page_size=12),
        json=_page([], page=2, total=2, total_pages=1, page_size=12),
    )

    jobs = WinTalentScraper(PORTAL, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == [A, B]


def test_an_empty_first_page_live_pages_contradict_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=CONFIG_URL, json=_config("1"))
    # A search that found nothing, cached as page 1.
    httpx_mock.add_response(
        method="POST",
        url=_list_url("1"),
        json=_page([], page=0, total=0, total_pages=0, page_size=0),
    )
    _add_live_page_2(httpx_mock, 50, [], is_reusable=True)
    _add_live_page_2(httpx_mock, 3, [C, D])
    _add_live_page_2(httpx_mock, 2, [B, C])
    _add_live_page_2(httpx_mock, 1, [X])

    with pytest.raises(ScraperError, match="read 4 of 5 jobs past its cached page 1"):
        WinTalentScraper(PORTAL, include_descriptions=False).fetch()


def test_rows_shifted_during_a_read_are_read_again(httpx_mock) -> None:
    a, b, c = (
        "6afbc5af80d178ea73ae261d",
        "6af4296380d178ea73a8b975",
        "6af2c1651a94d530979396c6",
    )
    layout = {"total": 3, "total_pages": 2, "page_size": 2}
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    # Between the two pages, job a is posted and another job closed: the
    # count holds at 3, but page 2 repeats job c and job a is missed.
    _add_list_page(httpx_mock, "2", 1, [b, c], **layout)
    _add_list_page(httpx_mock, "2", 2, [c], **layout)
    _add_list_page(httpx_mock, "2", 1, [a, b], **layout)
    _add_list_page(httpx_mock, "2", 2, [c], **layout)
    scraper = WinTalentScraper(PORTAL, include_descriptions=False)
    scraper.retry_routes = ROUTES

    jobs = scraper.fetch()

    assert [job.ats_id for job in jobs] == [a, b, c]


def test_a_listing_read_again_goes_out_through_the_next_address_and_stays_there(
    httpx_mock, monkeypatch, listing_waits
) -> None:
    a, b, c = (
        "6afbc5af80d178ea73ae261d",
        "6af4296380d178ea73a8b975",
        "6af2c1651a94d530979396c6",
    )
    layout = {"total": 3, "total_pages": 2, "page_size": 2}
    scraper = WinTalentScraper(PORTAL, include_descriptions=False)
    scraper.retry_routes = ROUTES
    fetchers = _routed(scraper, monkeypatch)
    sent: list[tuple[str, str | None]] = []
    pages = iter([
        _page([_item(b), _item(c)], page=1, **layout),
        _page([_item(c)], page=2, **layout),
        _page([_item(a), _item(b)], page=1, **layout),
        _page([_item(c)], page=2, **layout),
        _page([_item("67b2a2c11eb80555b7a39fb9")]),
    ])

    def answer(request):
        sent.append((request.url.params.get("recruitType"), fetchers[-1].proxy))
        return httpx.Response(200, json=next(pages))

    httpx_mock.add_response(url=CONFIG_URL, json=_config("2", "3"))
    httpx_mock.add_callback(answer, method="POST", is_reusable=True)

    jobs = scraper.fetch()

    assert len(jobs) == 4
    # The second read and the recruit type after it go through the next
    # address, with no wait.
    assert sent == [
        ("2", None), ("2", None), ("2", ROUTES[0]), ("2", ROUTES[0]), ("3", ROUTES[0]),
    ]
    assert listing_waits == []


def test_a_listing_whose_pages_disagree_on_the_only_address_fails_at_once(
    httpx_mock, listing_waits
) -> None:
    layout = {"total": 3, "total_pages": 2, "page_size": 2}
    httpx_mock.add_response(url=CONFIG_URL, json=_config("2"))
    _add_list_page(
        httpx_mock, "2", 1,
        ["6af4296380d178ea73a8b975", "6af2c1651a94d530979396c6"], **layout,
    )
    _add_list_page(httpx_mock, "2", 2, ["6af2c1651a94d530979396c6"], **layout)

    with pytest.raises(ScraperError, match="no other address to read it again through"):
        WinTalentScraper(PORTAL, include_descriptions=False).fetch()

    assert listing_waits == []
    assert len(httpx_mock.get_requests(url=_list_url("2", 1))) == 1


def test_non_success_state_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=CONFIG_URL,
        json={"state": "500", "type": "error", "msg": "官网不存在"},
    )

    with pytest.raises(ScraperError, match="state='500'"):
        WinTalentScraper(PORTAL).fetch()


def test_fetches_legacy_server_rendered_jobs(httpx_mock) -> None:
    httpx_mock.add_response(
        url=(
            f"{LEGACY_LIST_URL}?pc.currentPage=1&pc.rowSize=1000"
        ),
        text=_legacy_html(
            [
                (
                    "c3e9b1bc3e10c241",
                    "综合管理专员",
                    "无线电研究中心",
                    "乌鲁木齐市",
                    "2026-07-29",
                ),
                (
                    "100da3e3a26ab97f",
                    "数字化转型研究员26SBZ37",
                    "技术与标准研究所",
                    "北京市",
                    "2026-07-27",
                ),
            ]
        ),
    )
    _mock_legacy_types(httpx_mock)

    jobs = WinTalentScraper(
        LEGACY_PORTAL,
        include_descriptions=False,
    ).fetch()

    assert len(jobs) == 2
    assert jobs[0].ats_id == "legacy:/wt/caict:c3e9b1bc3e10c241"
    assert jobs[0].title == "综合管理专员"
    assert jobs[0].company == "中国信通院"
    assert jobs[0].department == "无线电研究中心"
    assert jobs[0].location == "乌鲁木齐市"
    assert jobs[0].country_iso == "CN"
    assert jobs[0].region == "Asia"
    assert jobs[0].posted_at == datetime(
        2026, 7, 28, 16, 0, tzinfo=UTC
    )
    assert jobs[0].raw["head_count"] == "1"
    assert "postIdEnc=c3e9b1bc3e10c241" in str(jobs[0].url)


def test_legacy_total_mismatch_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=(
            f"{LEGACY_LIST_URL}?pc.currentPage=1&pc.rowSize=1000"
        ),
        text=_legacy_html(
            [
                (
                    "c3e9b1bc3e10c241",
                    "综合管理专员",
                    "无线电研究中心",
                    "北京市",
                    "2026-07-29",
                )
            ],
            total=2,
        ),
    )

    with pytest.raises(ScraperError, match="expected 2 jobs"):
        WinTalentScraper(LEGACY_PORTAL).fetch()


def test_legacy_repeated_page_fails_closed(httpx_mock) -> None:
    row = (
        "c3e9b1bc3e10c241",
        "综合管理专员",
        "无线电研究中心",
        "北京市",
        "2026-07-29",
    )
    for page in (1, 2):
        httpx_mock.add_response(
            url=f"{LEGACY_LIST_URL}?pc.currentPage={page}&pc.rowSize=1000",
            text=_legacy_html([row], total=1001),
        )

    with pytest.raises(
        ScraperError, match="repeated page 2 without new job IDs"
    ):
        WinTalentScraper(LEGACY_PORTAL).fetch()


def test_legacy_listing_with_jobs_and_a_total_of_zero_fails_closed(
    httpx_mock,
) -> None:
    httpx_mock.add_response(
        url=f"{LEGACY_LIST_URL}?pc.currentPage=1&pc.rowSize=1000",
        text=_legacy_html(
            [
                (
                    "c3e9b1bc3e10c241",
                    "综合管理专员",
                    "无线电研究中心",
                    "北京市",
                    "2026-07-29",
                )
            ],
            total=0,
        ),
    )

    with pytest.raises(ScraperError, match="1 jobs with a total of zero"):
        WinTalentScraper(LEGACY_PORTAL).fetch()


def test_legacy_listing_without_jobs_and_a_total_of_zero_is_empty(
    httpx_mock,
) -> None:
    httpx_mock.add_response(
        url=f"{LEGACY_LIST_URL}?pc.currentPage=1&pc.rowSize=1000",
        text=_legacy_html([], total=0),
    )

    assert WinTalentScraper(LEGACY_PORTAL).fetch() == []


def test_legacy_jobs_take_the_link_of_their_recruit_type_and_its_text(httpx_mock) -> None:
    other = ("100da3e3a26ab97f", "数字化转型研究员", "技术与标准研究所", "北京市", "2026-07-27")
    only_typed = ("aa11bb22cc33dd44", "实习生", "技术与标准研究所", "北京市", "2026-07-26")
    httpx_mock.add_response(url=_legacy_list_url(), text=_legacy_html([LEGACY_ROW, other]))
    # Type 3 is not filtered on: it lists every job, as the default list does.
    _mock_legacy_types(httpx_mock, {"1": 1, "2": 2, "3": 3})
    httpx_mock.add_response(url=_legacy_list_url(recruit_type="1"), text=_legacy_html([LEGACY_ROW], recruit_type="1"))
    httpx_mock.add_response(
        url=_legacy_list_url(recruit_type="2"), text=_legacy_html([LEGACY_ROW, only_typed], recruit_type="2"))
    httpx_mock.add_response(
        url=f"https://www.hotjob.cn/wt/caict/web/index/webPosition210!getOnePosition?postIdEnc={LEGACY_ROW[0]}"
            "&recruitType=1&brandCode=1",
        text=LEGACY_JOB_PAGE,
    )
    httpx_mock.add_response(
        url="https://www.hotjob.cn/wt/caict/web/index/webPosition210!getOnePosition?postIdEnc=aa11bb22cc33dd44"
            "&recruitType=2&brandCode=1",
        text=LEGACY_CLOSED_PAGE,
    )

    jobs = {str(job.ats_id).rsplit(":", 1)[1]: job for job in WinTalentScraper(LEGACY_PORTAL).fetch()}

    # The default list's link opens no page: that job keeps it, without a text and without a request.
    assert set(jobs) == {LEGACY_ROW[0], other[0]}
    assert "recruitType=1" in str(jobs[LEGACY_ROW[0]].url)
    assert jobs[LEGACY_ROW[0]].raw["recruit_type"] == "1"
    assert jobs[LEGACY_ROW[0]].description == (
        "工作内容/职位描述\n1、负责综合管理工作。\n2、协助部门日常运营。\n\n任职要求\n1、本科及以上学历。"
    )
    assert jobs[other[0]].raw["recruit_type"] is None
    assert jobs[other[0]].description is None


def test_a_legacy_job_listed_only_under_its_recruit_type_is_read(httpx_mock) -> None:
    only_typed = ("aa11bb22cc33dd44", "实习生", "技术与标准研究所", "北京市", "2026-07-26")
    httpx_mock.add_response(url=_legacy_list_url(), text=_legacy_html([LEGACY_ROW]))
    _mock_legacy_types(httpx_mock, {"2": 1, "4": 2})
    httpx_mock.add_response(url=_legacy_list_url(recruit_type="2"), text=_legacy_html([only_typed], recruit_type="2"))

    jobs = WinTalentScraper(LEGACY_PORTAL, include_descriptions=False).fetch()

    assert [str(job.ats_id).rsplit(":", 1)[1] for job in jobs] == [LEGACY_ROW[0], only_typed[0]]
    assert jobs[1].raw["recruit_type"] == "2"


def test_a_legacy_list_that_links_another_recruit_type_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=_legacy_list_url(), text=_legacy_html([LEGACY_ROW, ("100da3e3a26ab97f", *LEGACY_ROW[1:])]))
    _mock_legacy_types(httpx_mock, {"1": 1})
    httpx_mock.add_response(url=_legacy_list_url(recruit_type="1"), text=_legacy_html([LEGACY_ROW], recruit_type=""))

    with pytest.raises(ScraperError, match="with another recruit type"):
        WinTalentScraper(LEGACY_PORTAL, include_descriptions=False).fetch()


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "dfmc.hotjob.cn/SU61d501d92f9d24431f65f608",
        "http://dfmc.hotjob.cn/SU61d501d92f9d24431f65f608",
        "https://evil.example/SU61d501d92f9d24431f65f608",
        "https://evil.hotjob.cn.attacker.io/SU61d501d92f9d24431f65f608",
        "https://dfmc.hotjob.cn/SU-not-valid",
        "https://www.hotjob.cn/wt/../caict",
        f"{PORTAL}?redirect=https://evil.example",
        f"https://user:pass@{HOST}/{SUITE}",
    ],
)
def test_rejects_untrusted_portal_urls(slug: str) -> None:
    with pytest.raises(ScraperError, match="WinTalent slug"):
        WinTalentScraper(slug)


def test_preserves_case_sensitive_suite_identifier() -> None:
    scraper = WinTalentScraper(PORTAL)

    assert scraper.suite == SUITE
    assert scraper.portal_url == PORTAL
