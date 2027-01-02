"""WinTalent / Hotjob multi-tenant ATS scraper.

WinTalent, operated by Dayee, serves public employer career sites on
``*.hotjob.cn``. Current sites use an anonymous JSON API under
``/wecruit``; older sites expose server-rendered listings below
``/wt/{tenant}``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple
from urllib.parse import parse_qs, quote, urljoin, urlparse

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._bs4 import bs4_soup
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

logger = logging.getLogger(__name__)

MODERN_PAGE_SIZE = 50
# Page 1 of a modern listing is served from a cache the portal keeps for about
# five minutes, filled by whichever request comes first, a visitor's search
# included: the page size, filters and cache-buster of a later request are
# ignored. The later pages are read live and keep the page size asked for, so
# a read whose page 2 disagrees with page 1 takes every row it can from live
# pages (``_read_past_first_page``). A recruit type whose pages still disagree
# is read again at once through the next of ``retry_routes``, never after
# waiting out that cache: with no other address, the board fails and is read
# again later.
LISTING_PASSES = 3
# The answer of a job page whose posting is closed while the list still
# shows it: "该职位招聘已经关闭，请关注其他职位，谢谢!".
_CLOSED_POSTING_STATE = "1017"
# A legacy job page's answer for the same, and for a link without its recruit type.
_LEGACY_CLOSED = "该职位招聘已经关闭"
DESCRIPTION_CONCURRENCY = 4
LEGACY_PAGE_SIZE = 1_000
# A legacy job page opens only with a recruit type that lists the job; the
# default list's links carry none and answer that the posting is closed. A
# legacy portal names no recruit types, so these are probed. One that the
# portal does not filter on lists every job, like the default list.
LEGACY_RECRUIT_TYPES = tuple(str(number) for number in range(1, 9))
MAX_PAGES = 10_000

_HOTJOB_HOST_RE = re.compile(
    r"(?:[a-z0-9-]+\.)*hotjob\.cn",
    re.IGNORECASE,
)
_SUITE_RE = re.compile(r"SU[a-f0-9]{24}", re.IGNORECASE)
_LEGACY_TENANT_RE = re.compile(
    r"[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?",
    re.IGNORECASE,
)
_POST_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,128}")
_LEGACY_TOTAL_RE = re.compile(r"共\s*(\d[\d,]*)\s*条(?:记录)?")
_RECRUIT_SUFFIX_RE = re.compile(
    r"(?:校园招聘|社会招聘|人才招聘|招聘官网|招聘网站|招聘中心|招聘)$"
)
# China Standard Time is UTC+8 all year (no daylight saving time), so a
# fixed offset is exact and needs no time zone database on the machine.
_CHINA_TIME = timezone(timedelta(hours=8))

# Labels of the portal's own work-type field. English labels are matched
# as whole words: "International" is not "intern".
_EMPLOYMENT_TYPES: tuple[tuple[re.Pattern[str], EmploymentType], ...] = (
    (re.compile(r"实习|\binterns?(?:hip)?\b"), "INTERN"),
    (re.compile(r"兼职|\bpart[ -]time\b"), "PART_TIME"),
    (re.compile(r"合同|\bcontract(?:or)?\b"), "CONTRACT"),
    (re.compile(r"临时|\btemporary\b"), "TEMPORARY"),
    (re.compile(r"全职|\bfull[ -]time\b"), "FULL_TIME"),
)

# The place of a job comes from the portal's region picker. Its first level
# is a division of mainland China, a division of Taiwan, Hong Kong, Macau,
# a country name, or a value such as "其它" or "全部地区". A country is
# given only for the names below, read from the picker itself (live
# portals, 13 Nov 2026) plus the provinces; any other value gives none.
_MAINLAND_NAMES = (
    "七台河市 万宁市 三亚市 三明市 三沙市 三门峡市 上海市 上饶市 东方市 "
    "东莞市 东营市 中卫市 中山市 临夏回族自治州 临汾市 临沂市 临沧市 临高县 "
    "丹东市 丽水市 丽江市 乌兰察布市 乌海市 乌鲁木齐市 乐东黎族自治县 乐山市 "
    "九江市 云南省 云浮市 五家渠市 五指山市 亳州市 仙桃市 伊春市 "
    "伊犁哈萨克自治州 佛山市 佳木斯市 保亭黎族苗族自治县 保定市 保山市 信阳市 "
    "儋州市 克孜勒苏柯尔克孜自治州 克拉玛依市 六安市 六盘水市 兰州市 兴安盟 "
    "内江市 内蒙古自治区 凉山彝族自治州 包头市 北京市 北屯市 北海市 十堰市 "
    "南京市 南充市 南宁市 南平市 南昌市 南通市 南阳市 博尔塔拉蒙古自治州 "
    "厦门市 双河市 双鸭山市 可克达拉市 台州市 合肥市 吉安市 吉林市 吉林省 "
    "吐鲁番市 吕梁市 吴忠市 周口市 呼伦贝尔市 呼和浩特市 和田地区 咸宁市 "
    "咸阳市 哈密市 哈尔滨市 唐山市 商丘市 商洛市 喀什地区 嘉兴市 嘉峪关市 "
    "四川省 四平市 固原市 图木舒克市 塔城地区 大兴安岭地区 大同市 大庆市 "
    "大理白族自治州 大连市 天水市 天津市 天门市 太原市 威海市 娄底市 孝感市 "
    "宁夏回族自治区 宁德市 宁波市 安庆市 安康市 安徽省 安阳市 安顺市 定安县 "
    "定西市 宜宾市 宜昌市 宜春市 宝鸡市 宣城市 宿州市 宿迁市 屯昌县 山东省 "
    "山南市 山西省 岳阳市 崇左市 巴中市 巴彦淖尔市 巴音郭楞蒙古自治州 常州市 "
    "常德市 平凉市 平顶山市 广东省 广元市 广安市 广州市 广西壮族自治区 庆阳市 "
    "廊坊市 延安市 延边朝鲜族自治州 开封市 张家口市 张家界市 张掖市 徐州市 "
    "德宏傣族景颇族自治州 德州市 德阳市 忻州市 怀化市 怒江傈僳族自治州 "
    "恩施土家族苗族自治州 惠州市 成都市 扬州市 承德市 抚州市 抚顺市 拉萨市 "
    "揭阳市 攀枝花市 文山壮族苗族自治州 文昌市 新乡市 新余市 新疆维吾尔自治区 "
    "无锡市 日喀则市 日照市 昆明市 昆玉市 昌吉回族自治州 昌江黎族自治县 昌都市 "
    "昭通市 晋中市 晋城市 普洱市 景德镇市 曲靖市 朔州市 朝阳市 本溪市 来宾市 "
    "杭州市 松原市 林芝市 果洛藏族自治州 枣庄市 柳州市 株洲市 桂林市 梅州市 "
    "梧州市 楚雄彝族自治州 榆林市 武威市 武汉市 毕节市 永州市 汉中市 汕头市 "
    "汕尾市 江苏省 江西省 江门市 池州市 沈阳市 沧州市 河北省 河南省 河池市 "
    "河源市 泉州市 泰安市 泰州市 泸州市 洛阳市 济南市 济宁市 济源市 浙江省 "
    "海东市 海北藏族自治州 海南省 海南藏族自治州 海口市 海西蒙古族藏族自治州 "
    "淄博市 淮北市 淮南市 淮安市 深圳市 清远市 温州市 渭南市 湖北省 湖南省 "
    "湖州市 湘潭市 湘西土家族苗族自治州 湛江市 滁州市 滨州市 漯河市 漳州市 "
    "潍坊市 潜江市 潮州市 澄迈县 濮阳市 烟台市 焦作市 牡丹江市 特克斯县 "
    "玉林市 玉树藏族自治州 玉溪市 珠海市 琼中黎族苗族自治县 琼海市 "
    "甘南藏族自治州 甘孜藏族自治州 甘肃省 白城市 白山市 白沙黎族自治县 白银市 "
    "百色市 益阳市 盐城市 盘锦市 眉山市 石嘴山市 石家庄市 石河子市 神农架林区 "
    "福州市 福建省 秦皇岛市 红河哈尼族彝族自治州 绍兴市 绥化市 绵阳市 聊城市 "
    "肇庆市 自贡市 舟山市 芜湖市 苏州市 茂名市 荆州市 荆门市 莆田市 莱芜市 "
    "菏泽市 萍乡市 营口市 葫芦岛市 蚌埠市 衡水市 衡阳市 衢州市 襄阳市 "
    "西双版纳傣族自治州 西宁市 西安市 西藏自治区 许昌市 贵州省 贵港市 贵阳市 "
    "贺州市 资阳市 赣州市 赤峰市 辽宁省 辽源市 辽阳市 达州市 运城市 连云港市 "
    "迪庆藏族自治州 通化市 通辽市 遂宁市 遵义市 邢台市 那曲市 邯郸市 邵阳市 "
    "郑州市 郴州市 鄂尔多斯市 鄂州市 酒泉市 重庆市 金华市 金昌市 钦州市 "
    "铁岭市 铁门关市 铜仁市 铜川市 铜陵市 银川市 锡林郭勒盟 锦州市 镇江市 "
    "长春市 长沙市 长治市 阜新市 阜阳市 防城港市 阳江市 阳泉市 阿克苏地区 "
    "阿勒泰地区 阿坝藏族羌族自治州 阿拉善盟 阿拉尔市 阿里地区 陇南市 陕西省 "
    "陵水黎族自治县 随州市 雅安市 青岛市 青海省 鞍山市 韶关市 马鞍山市 "
    "驻马店市 鸡西市 鹤壁市 鹤岗市 鹰潭市 黄冈市 黄南藏族自治州 黄山市 黄石市 "
    "黑河市 黑龙江省 黔东南苗族侗族自治州 黔南布依族苗族自治州 "
    "黔西南布依族苗族自治州 齐齐哈尔市 龙岩市 "
)
_TAIWAN_NAMES = (
    "云林县 南投县 台东县 台中市 台北市 台南市 嘉义县 嘉义市 基隆市 宜兰县 "
    "屏东县 彰化县 新北市 新竹县 新竹市 桃园市 澎湖县 花莲县 苗栗县 连江县 "
    "金门县 高雄市 "
)
_PLACE_COUNTRY: dict[str, str] = {
    **dict.fromkeys(_MAINLAND_NAMES.split(), "CN"),
    **dict.fromkeys(("北京", "上海", "天津", "重庆"), "CN"),
    **dict.fromkeys(_TAIWAN_NAMES.split(), "TW"),
    **dict.fromkeys(("台湾", "台湾省"), "TW"),
    **dict.fromkeys(("香港", "香港特别行政区"), "HK"),
    **dict.fromkeys(("澳门", "澳门特别行政区"), "MO"),
}


class _PostingClosedError(Exception):
    """The job page says the posting is closed."""


class _ListingMovedError(ScraperError):
    """The pages of one read of a listing do not add up to one list."""


class _ModernPage(NamedTuple):
    """One page of a modern listing, as the portal reports it."""

    total: int
    pages: int
    page_size: int
    items: list[dict[str, Any]]


class _Listed:
    """The jobs of one recruit type, each once, by its row in the listing."""

    def __init__(self, scraper: WinTalentScraper, recruit_type: str) -> None:
        self.scraper = scraper
        self.recruit_type = recruit_type
        self.ids: set[str] = set()
        self._rows: list[tuple[int, Job]] = []

    def add(self, job: Job, row: int) -> bool:
        job_id = str(job.ats_id)
        if job_id in self.ids:
            return False
        self.ids.add(job_id)
        self._rows.append((row, job))
        return True

    def take(self, form: _ModernPage, page: int) -> int:
        """Adds the jobs of ``form``, page ``page``; returns how many were new."""
        first_row = (page - 1) * form.page_size + 1
        return sum(
            self.add(self.scraper._parse_modern_job(item, self.recruit_type), first_row + index)
            for index, item in enumerate(form.items)
        )

    def complete(self, total: int) -> list[Job]:
        if len(self.ids) != total:
            raise _ListingMovedError(
                f"WinTalent ({self.scraper.portal_url}) expected "
                f"{total} jobs, received {len(self.ids)} distinct ones"
            )
        return self.jobs()

    def jobs(self) -> list[Job]:
        return [job for _, job in sorted(self._rows, key=lambda row: row[0])]


@ScraperRegistry.register(ATSType.WINTALENT)
class WinTalentScraper(BaseScraper):
    """Scrape one current or legacy WinTalent employer portal."""

    ats = ATSType.WINTALENT
    default_headers: ClassVar[dict[str, str]] = {
        # The WAF in front of wecruit.hotjob.cn answers 405 to a bare
        # "Mozilla/5.0".
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/147.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        company_name: str | None = None,
    ) -> None:
        if "://" not in company_slug:
            raise ScraperError(
                "WinTalent slug must be a credential-free HTTPS "
                "hotjob.cn employer URL"
            )
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        parsed = urlparse(
            company_slug
            if "://" in company_slug
            else f"https://{company_slug}"
        )
        host = (parsed.hostname or "").casefold()
        if (
            parsed.scheme.casefold() != "https"
            or not _HOTJOB_HOST_RE.fullmatch(host)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ScraperError(
                "WinTalent slug must be a credential-free HTTPS "
                "hotjob.cn employer URL"
            )
        segments = [
            segment for segment in parsed.path.split("/") if segment
        ]
        if len(segments) == 1 and _SUITE_RE.fullmatch(segments[0]):
            self.variant = "modern"
            self.suite = segments[0]
            self.legacy_tenant = None
            path = f"/{self.suite}"
        elif (
            len(segments) == 2
            and segments[0].casefold() == "wt"
            and _LEGACY_TENANT_RE.fullmatch(segments[1])
        ):
            self.variant = "legacy"
            self.suite = None
            self.legacy_tenant = segments[1]
            path = f"/wt/{segments[1]}"
        else:
            raise ScraperError(
                "WinTalent slug must end in /SU<24 hex chars> or "
                "/wt/<legacy tenant>"
            )
        self.host = host
        self.base_url = f"https://{host}"
        self.portal_url = f"{self.base_url}{path}"
        self.company_slug = self.portal_url
        self.company_name = _clean_text(company_name)
        self._resolved_company: str | None = None
        # Recruit types the portal itself names as internships.
        self._intern_recruit_types: frozenset[str] = frozenset()
        self._cache_bust = _new_cache_bust()

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher() as fetch:
            if self.variant == "modern":
                return await self._fetch_modern(fetch)
            return await self._fetch_legacy(fetch)

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        variant = job.raw.get("variant") if job.raw else None
        if variant not in ("modern", "legacy"):
            return None

        async def run() -> str | None:
            async with self.make_fetcher() as fetch:
                try:
                    if variant == "legacy":
                        return await self._fetch_legacy_description(fetch, job)
                    return await self._fetch_modern_description(fetch, job)
                except _PostingClosedError:
                    return None

        return self._run_sync(run())

    async def _fetch_modern(self, fetch: Fetcher) -> list[Job]:
        assert self.suite is not None
        config = await fetch.get_json(
            f"{self.base_url}/wecruit/suite/config/{self.suite}"
        )
        data = _modern_data(
            config,
            provider=f"WinTalent ({self.portal_url}) config",
        )
        self._resolved_company = (
            self.company_name
            or _clean_text(data.get("companyName"))
            or _clean_text(data.get("suiteName"))
            or self.host.split(".", 1)[0]
        )
        recruit_map = data.get("recruitTypeNameMap")
        if not isinstance(recruit_map, dict):
            raise ScraperError(
                f"WinTalent ({self.portal_url}) config is missing "
                "recruitTypeNameMap"
            )
        recruit_types = sorted(
            {
                key.split("_", 1)[0]
                for raw_key in recruit_map
                if (key := str(raw_key)).split("_", 1)[0].isdigit()
            },
            key=int,
        )
        if not recruit_types:
            raise ScraperError(
                f"WinTalent ({self.portal_url}) config has no recruit types"
            )
        # The number of a recruit type says nothing fixed: "12" is
        # "实习生招聘" on most portals and "博士招聘" or "飞行招聘" on
        # others. Its name, as the portal gives it, decides.
        self._intern_recruit_types = frozenset(
            recruit_type
            for recruit_type in recruit_types
            if _employment_type(
                " ".join(
                    name
                    for raw_key, value in recruit_map.items()
                    if str(raw_key).split("_", 1)[0] == recruit_type
                    and (name := _clean_text(value)) is not None
                )
            )
            == "INTERN"
        )

        jobs: list[Job] = []
        seen: set[str] = set()
        for recruit_type in recruit_types:
            await self._fetch_modern_recruit_type(
                fetch,
                recruit_type,
                jobs,
                seen,
            )
        if self.include_descriptions:
            await self._hydrate_descriptions(fetch, jobs)
        return jobs

    async def _fetch_modern_recruit_type(
        self,
        fetch: Fetcher,
        recruit_type: str,
        jobs: list[Job],
        seen: set[str],
    ) -> None:
        for listing_pass in range(1, LISTING_PASSES + 1):
            try:
                listed = await self._read_modern_recruit_type(
                    fetch,
                    recruit_type,
                )
            except _ListingMovedError as error:
                if listing_pass == LISTING_PASSES:
                    raise ScraperError(
                        f"{error} (read {LISTING_PASSES} times)"
                    ) from error
                if not fetch.rotate(
                    self.portal_url,
                    f"recruit_type={recruit_type} pages disagreed",
                ):
                    raise ScraperError(
                        f"{error} (no other address to read it again through)"
                    ) from error
                logger.warning(
                    "WinTalent (%s) recruit_type=%s read again through "
                    "another address: %s",
                    self.portal_url,
                    recruit_type,
                    error,
                )
                continue
            # ``seen`` holds the ids of the whole portal and only removes a
            # job listed under two recruit types.
            for job in listed:
                job_id = str(job.ats_id)
                if job_id in seen:
                    continue
                seen.add(job_id)
                jobs.append(job)
            return

    async def _read_modern_recruit_type(
        self,
        fetch: Fetcher,
        recruit_type: str,
    ) -> list[Job]:
        # Its own cache-buster, so no cache on the way replays an earlier read.
        cache_bust = _new_cache_bust()
        first = await self._modern_page(
            fetch, recruit_type, 1, MODERN_PAGE_SIZE, cache_bust
        )
        if first.total and first.pages != (
            computed := math.ceil(first.total / first.page_size)
        ):
            raise ScraperError(
                f"WinTalent ({self.portal_url}) reports "
                f"totalPage={first.pages}, expected {computed} "
                f"for dataCount={first.total} and "
                f"pageSize={first.page_size}"
            )
        listed = _Listed(self, recruit_type)
        listed.take(first, 1)
        # Page 1 empty, or at another page size than asked, may be another
        # request's answer, such as a visitor's search: page 2 confirms its
        # count even when page 1 holds every job.
        if first.total and first.pages <= 1 and first.page_size == MODERN_PAGE_SIZE:
            return listed.complete(first.total)
        size = first.page_size or MODERN_PAGE_SIZE
        page = 2
        while True:
            form = await self._modern_page(
                fetch, recruit_type, page, size, cache_bust
            )
            if form.total and form.page_size != size:
                raise ScraperError(
                    f"WinTalent ({self.portal_url}) page size changed "
                    f"from {size} to {form.page_size} while fetching"
                )
            if (form.total, form.pages) != (first.total, first.pages):
                message = (
                    f"WinTalent ({self.portal_url}) pagination "
                    f"metadata changed while fetching: page 1 reported "
                    f"{first.total} jobs on {first.pages} pages, "
                    f"page {page} {form.total} on {form.pages}"
                )
                if page > 2:
                    raise _ListingMovedError(message)
                logger.warning("%s: reading past page 1", message)
                return await self._read_past_first_page(
                    fetch, recruit_type, first.items, cache_bust
                )
            if page > first.pages:
                # Page 1 held every job: page 2 is empty.
                return listed.complete(first.total)
            if not form.items:
                raise _ListingMovedError(
                    f"WinTalent ({self.portal_url}) pagination stopped "
                    f"at {len(listed.ids)} of {first.total} jobs"
                )
            if listed.take(form, page) == 0:
                raise _ListingMovedError(
                    f"WinTalent ({self.portal_url}) repeated page {page} "
                    "without new job IDs"
                )
            if page >= first.pages:
                return listed.complete(first.total)
            if page >= MAX_PAGES:
                raise ScraperError(
                    f"WinTalent ({self.portal_url}) reached the {MAX_PAGES}-page "
                    "safety cap"
                )
            page += 1

    async def _read_past_first_page(
        self,
        fetch: Fetcher,
        recruit_type: str,
        first_items: list[dict[str, Any]],
        cache_bust: str,
    ) -> list[Job]:
        """The jobs of a recruit type whose page 1 disagrees with page 2.

        Page 1 may hold another request's answer for minutes (see
        ``LISTING_PASSES``). The later pages are live and keep the page size
        asked for: pages 2 on give rows ``size + 1`` on, page 2 at halved
        page sizes rows 2 to ``size``, and row 1 is the one job of the cached
        page 1 that no live page lists, once its own page shows it open."""
        listed = _Listed(self, recruit_type)
        live = await self._modern_page(
            fetch, recruit_type, 2, MODERN_PAGE_SIZE, cache_bust
        )
        total, size = live.total, live.page_size
        if total == 0:
            return []
        pages = math.ceil(total / size)
        if live.pages != pages:
            raise ScraperError(
                f"WinTalent ({self.portal_url}) reports totalPage={live.pages}, "
                f"expected {pages} for dataCount={total} and pageSize={size}"
            )
        if pages > MAX_PAGES:
            raise ScraperError(
                f"WinTalent ({self.portal_url}) reached the {MAX_PAGES}-page "
                "safety cap"
            )
        listed.take(live, 2)
        reads = [(page, size) for page in range(3, pages + 1)]
        # Page 2 of ``step`` rows holds rows ``step + 1`` to ``2 * step``.
        step = min(size, total)
        while step > 1:
            step = (step + 1) // 2
            reads.append((2, step))
        for page, page_size in reads:
            form = await self._modern_page(
                fetch, recruit_type, page, page_size, cache_bust
            )
            if form.page_size != page_size:
                raise ScraperError(
                    f"WinTalent ({self.portal_url}) served {form.page_size} "
                    f"rows a page for pageSize={page_size}"
                )
            if form.total != total:
                raise _ListingMovedError(
                    f"WinTalent ({self.portal_url}) recruit_type={recruit_type} "
                    f"counted {total} jobs on page 2, then {form.total}"
                )
            if page > 2 and not form.items:
                raise _ListingMovedError(
                    f"WinTalent ({self.portal_url}) pagination stopped "
                    f"at page {page} of {pages}"
                )
            listed.take(form, page)
        unlisted = [
            job
            for item in first_items
            if str((job := self._parse_modern_job(item, recruit_type)).ats_id)
            not in listed.ids
        ]
        # The cached page may hold a job closed since, in place of the
        # live row 1: only an open job missing from rows 2 on is row 1.
        if (
            len(unlisted) == 1
            and len(listed.ids) == total - 1
            and await self._posting_open(fetch, unlisted[0])
        ):
            listed.add(unlisted[0], 1)
        if len(listed.ids) != total:
            raise _ListingMovedError(
                f"WinTalent ({self.portal_url}) recruit_type={recruit_type} "
                f"read {len(listed.ids)} of {total} jobs past its cached page 1"
            )
        return listed.jobs()

    async def _posting_open(self, fetch: Fetcher, job: Job) -> bool:
        """Whether the job's own page shows the posting open."""
        if (
            _clean_text(job.raw.get("suite")) is None
            or _clean_text(job.raw.get("recruit_type")) is None
        ):
            return False
        try:
            await self._fetch_modern_description(fetch, job)
        except (_PostingClosedError, ScraperError, ValueError):
            return False
        return True

    async def _modern_page(
        self,
        fetch: Fetcher,
        recruit_type: str,
        page: int,
        page_size: int,
        cache_bust: str,
    ) -> _ModernPage:
        assert self.suite is not None
        response = await fetch.request(
            "POST",
            f"{self.base_url}/wecruit/positionInfo/listPosition/{self.suite}",
            params={
                "recruitType": recruit_type,
                "currentPage": page,
                "pageSize": page_size,
                "_": f"{cache_bust}-{recruit_type}-{page}",
            },
            headers={
                "Accept": "application/json",
                "Referer": f"{self.portal_url}/mc/position/society",
            },
        )
        data = _modern_data(
            response.json(),
            provider=(
                f"WinTalent ({self.portal_url}) recruit_type="
                f"{recruit_type} page={page}"
            ),
        )
        page_form = data.get("pageForm")
        if not isinstance(page_form, dict):
            raise ScraperError(
                f"WinTalent ({self.portal_url}) page {page} is "
                "missing pageForm"
            )
        items = page_form.get("pageData")
        if not isinstance(items, list):
            raise ScraperError(
                f"WinTalent ({self.portal_url}) page {page} is "
                "missing pageData"
            )
        total = _required_nonnegative_int(
            page_form.get("dataCount"),
            field="dataCount",
            portal=self.portal_url,
        )
        pages = _required_nonnegative_int(
            page_form.get("totalPage"),
            field="totalPage",
            portal=self.portal_url,
        )
        if total == 0:
            # An empty listing reports page 0 of size 0.
            if items or pages != 0:
                raise ScraperError(
                    f"WinTalent ({self.portal_url}) returned "
                    "inconsistent empty pagination metadata"
                )
            return _ModernPage(0, 0, 0, [])
        reported_page = _coerce_int(page_form.get("currentPage"))
        if reported_page is not None and reported_page != page:
            raise ScraperError(
                f"WinTalent ({self.portal_url}) requested page {page}, "
                f"received page {reported_page}"
            )
        form = _ModernPage(
            total=total,
            pages=pages,
            page_size=_required_positive_int(
                page_form.get("pageSize"),
                field="pageSize",
                portal=self.portal_url,
            ),
            items=items,
        )
        if len(items) > form.page_size:
            raise ScraperError(
                f"WinTalent ({self.portal_url}) page {page} returned "
                f"{len(items)} rows for pageSize={form.page_size}"
            )
        if not all(isinstance(item, dict) for item in items):
            raise ScraperError(
                f"WinTalent ({self.portal_url}) page {page} "
                "returned a malformed job"
            )
        return form

    def _parse_modern_job(
        self,
        item: dict[str, Any],
        recruit_type: str,
    ) -> Job:
        assert self.suite is not None
        post_id = _required_post_id(
            item.get("postId"),
            portal=self.portal_url,
        )
        title = _required_text(
            item.get("postName"),
            field="postName",
            portal=self.portal_url,
        )
        company = (
            _clean_text(item.get("company"))
            or self._resolved_company
            or self.host.split(".", 1)[0]
        )
        canonical_url = (
            f"{self.portal_url}/mc/detail?"
            f"postId={quote(post_id, safe='')}&"
            f"recruitType={quote(recruit_type, safe='')}"
        )
        employment = _clean_text(item.get("workTypeStr"))
        location = _clean_text(item.get("workPlaceStr"))
        country_iso, region = _location_geography(location)
        raw = {
            "variant": "modern",
            "portal_url": self.portal_url,
            "suite": self.suite,
            "recruit_type": recruit_type,
        }
        for source, destination in (
            ("externalKey", "external_key"),
            ("postCode", "post_code"),
            ("postType", "post_type"),
            ("postTypeName", "post_type_name"),
            ("orgCode", "org_code"),
            ("projectId", "project_id"),
            ("projectName", "project_name"),
            ("educationStr", "education"),
            ("endDate", "end_date"),
            ("publishDate", "updated_at"),
            ("longTermRelease", "long_term_release"),
        ):
            value = item.get(source)
            if value not in (None, "", [], {}):
                raw[destination] = value
        return Job(
            url=canonical_url,
            title=title,
            company=company,
            ats_type=ATSType.WINTALENT,
            ats_id=post_id,
            location=location,
            country_iso=country_iso,
            region=region,
            employment_type=(
                _employment_type(employment)
                # Without a work type, a job on the portal's internship
                # board is an internship.
                or (
                    "INTERN"
                    if employment is None
                    and recruit_type in self._intern_recruit_types
                    else None
                )
            ),
            department=_clean_text(item.get("department")),
            requisition_id=(
                _clean_text(item.get("postCode"))
                or _clean_text(item.get("externalKey"))
            ),
            apply_url=canonical_url,
            commitment=employment,
            posted_at=(
                _parse_china_datetime(item.get("publishFirstDate"))
                or _parse_china_datetime(item.get("publishDate"))
            ),
            fetched_at=datetime.now(UTC),
            raw=raw,
        )

    async def _fetch_modern_description(
        self,
        fetch: Fetcher,
        job: Job,
    ) -> str | None:
        suite = _clean_text(job.raw.get("suite"))
        recruit_type = _clean_text(job.raw.get("recruit_type"))
        if suite is None or recruit_type is None:
            return None
        response = await fetch.request(
            "POST",
            (
                f"{self.base_url}/wecruit/positionInfo/"
                f"listPositionDetail/{suite}"
            ),
            params={
                "postId": str(job.ats_id),
                "recruitType": recruit_type,
                "_": self._cache_bust,
            },
            headers={
                "Accept": "application/json",
                "Referer": str(job.url),
            },
        )
        payload = response.json()
        if (
            isinstance(payload, dict)
            and str(payload.get("state")) == _CLOSED_POSTING_STATE
        ):
            raise _PostingClosedError
        data = _modern_data(
            payload,
            provider=f"WinTalent job {job.ats_id}",
        )
        return _join_sections(
            ("工作内容", data.get("workContent")),
            ("任职要求", data.get("serviceCondition")),
        )

    async def _hydrate_descriptions(
        self,
        fetch: Fetcher,
        jobs: list[Job],
    ) -> None:
        semaphore = asyncio.Semaphore(DESCRIPTION_CONCURRENCY)
        closed: set[str] = set()

        async def hydrate(job: Job) -> None:
            async with semaphore:
                try:
                    description = await (
                        self._fetch_legacy_description(fetch, job)
                        if (job.raw or {}).get("variant") == "legacy"
                        else self._fetch_modern_description(fetch, job)
                    )
                except _PostingClosedError:
                    closed.add(str(job.ats_id))
                    return
                except ScraperError as error:
                    # The job is kept without its description; say why.
                    logger.warning(
                        "WinTalent description not read for %s: %s",
                        job.url,
                        error,
                    )
                    return
                if description:
                    job.description = description[:25_000]

        await asyncio.gather(*(hydrate(job) for job in jobs))
        # A posting its own page calls closed is not a job any more.
        if closed:
            jobs[:] = [job for job in jobs if str(job.ats_id) not in closed]

    async def _fetch_legacy(self, fetch: Fetcher) -> list[Job]:
        jobs = await self._read_legacy_list(fetch, None)
        if not jobs:
            return jobs
        listed = {str(job.ats_id): job for job in jobs}
        for ats_id, typed in (await self._legacy_typed_jobs(fetch, len(jobs))).items():
            if (job := listed.get(ats_id)) is None:
                # Listed under its recruit type only, not in the default list.
                jobs.append(typed)
                continue
            job.url = typed.url
            job.apply_url = typed.apply_url
            job.raw = {**(job.raw or {}), "recruit_type": (typed.raw or {}).get("recruit_type")}
        if self.include_descriptions:
            await self._hydrate_descriptions(fetch, jobs)
        return jobs

    async def _legacy_typed_jobs(
        self, fetch: Fetcher, listed: int
    ) -> dict[str, Job]:
        """The jobs of each recruit type the portal filters on, by ``ats_id``:
        their links open the job's page. A type that lists as many jobs as
        the portal lists in all is not filtered on and is left out."""
        totals: dict[str, int] = {}
        for recruit_type in LEGACY_RECRUIT_TYPES:
            html = await self._legacy_page(fetch, 1, 1, recruit_type)
            totals[recruit_type] = _legacy_total(
                bs4_soup(html, scraper="WinTalent"), portal=self.portal_url
            )
        most = max(totals.values(), default=0)
        bound = most if most > listed else listed
        found: dict[str, Job] = {}
        for recruit_type, total in totals.items():
            if not 0 < total < bound:
                continue
            for job in await self._read_legacy_list(fetch, recruit_type):
                found.setdefault(str(job.ats_id), job)
        return found

    async def _legacy_page(
        self,
        fetch: Fetcher,
        page: int,
        size: int,
        recruit_type: str | None,
    ) -> str:
        params: dict[str, Any] = {"pc.currentPage": page, "pc.rowSize": size}
        if recruit_type is not None:
            params["recruitType"] = recruit_type
        return await fetch.get_text(
            f"{self.portal_url}/web/index/webPosition210!getPostListByConditionShowPic",
            params=params,
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Referer": f"{self.portal_url}/web/index",
            },
        )

    async def _read_legacy_list(
        self, fetch: Fetcher, recruit_type: str | None
    ) -> list[Job]:
        assert self.legacy_tenant is not None
        endpoint = (
            f"{self.portal_url}/web/index/"
            "webPosition210!getPostListByConditionShowPic"
        )
        listing = (
            self.portal_url
            if recruit_type is None
            else f"{self.portal_url} recruit_type={recruit_type}"
        )
        jobs: list[Job] = []
        seen: set[str] = set()
        expected_total: int | None = None
        total_pages = 1
        for page in range(1, MAX_PAGES + 1):
            html = await self._legacy_page(
                fetch, page, LEGACY_PAGE_SIZE, recruit_type
            )
            page_jobs, page_total, page_company = _parse_legacy_page(
                html,
                endpoint=endpoint,
                portal=self.portal_url,
                fallback_company=(
                    self.company_name
                    or self._resolved_company
                    or ""
                ),
            )
            if self._resolved_company is None:
                self._resolved_company = (
                    self.company_name
                    or page_company
                    or self.legacy_tenant
                )
            if expected_total is None:
                expected_total = page_total
                total_pages = max(
                    1,
                    math.ceil(expected_total / LEGACY_PAGE_SIZE),
                )
                if expected_total == 0:
                    if page_jobs:
                        raise ScraperError(
                            f"WinTalent legacy ({listing}) lists "
                            f"{len(page_jobs)} jobs with a total of zero"
                        )
                    return []
            elif page_total != expected_total:
                raise ScraperError(
                    f"WinTalent legacy ({listing}) total changed "
                    "while paginating"
                )
            if not page_jobs:
                raise ScraperError(
                    f"WinTalent legacy ({listing}) pagination "
                    f"stopped at page {page} of {total_pages}"
                )
            new_count = 0
            for job in page_jobs:
                if job.ats_id in seen:
                    continue
                seen.add(str(job.ats_id))
                if recruit_type is not None and (job.raw or {}).get("recruit_type") != recruit_type:
                    raise ScraperError(
                        f"WinTalent legacy ({listing}) links job "
                        f"{job.ats_id} with another recruit type"
                    )
                jobs.append(job)
                new_count += 1
            if new_count == 0 and len(jobs) < expected_total:
                raise ScraperError(
                    f"WinTalent legacy ({listing}) repeated "
                    f"page {page} without new job IDs"
                )
            if page >= total_pages:
                break
        else:
            raise ScraperError(
                f"WinTalent legacy ({listing}) reached the "
                f"{MAX_PAGES}-page safety cap"
            )
        if expected_total is not None and len(jobs) != expected_total:
            raise ScraperError(
                f"WinTalent legacy ({listing}) expected "
                f"{expected_total} jobs, parsed {len(jobs)}"
            )
        return jobs

    async def _fetch_legacy_description(
        self, fetch: Fetcher, job: Job
    ) -> str | None:
        if not (job.raw or {}).get("recruit_type"):
            # A link without a recruit type only answers that the posting is closed.
            return None
        html = await fetch.get_text(
            str(job.url),
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Referer": f"{self.portal_url}/web/index",
            },
        )
        return _legacy_description(html, job=str(job.ats_id))


def _new_cache_bust() -> str:
    return str(time.time_ns())


def _modern_data(payload: object, *, provider: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ScraperError(f"{provider} returned a non-object payload")
    if str(payload.get("state")) != "200":
        raise ScraperError(
            f"{provider} returned state={payload.get('state')!r}"
        )
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ScraperError(f"{provider} returned no data object")
    return data


def _legacy_total(soup: Any, *, portal: str) -> int:
    text = soup.get_text(" ", strip=True)
    total_match = _LEGACY_TOTAL_RE.search(text)
    if total_match is None:
        raise ScraperError(
            f"WinTalent legacy ({portal}) listing has no total count"
        )
    return int(total_match.group(1).replace(",", ""))


def _legacy_description(html: str, *, job: str) -> str | None:
    """The sections of a legacy job page: each heading of its content with
    the paragraph that follows it."""
    soup = bs4_soup(html, scraper="WinTalent")
    content = soup.select_one("div.position_content")
    if content is None:
        if _LEGACY_CLOSED in soup.get_text(" ", strip=True):
            raise _PostingClosedError
        raise ScraperError(f"WinTalent legacy job {job} page has no posting")
    sections: list[tuple[str, object]] = []
    for heading in content.select("div[class^='position_content_title']"):
        body = heading.find_next_sibling()
        if body is None or body.name != "p":
            continue
        title = _clean_text(heading.get_text(" ", strip=True)) or ""
        sections.append((title.rstrip("：:"), body.decode_contents()))
    return _join_sections(*sections)


def _parse_legacy_page(
    html: str,
    *,
    endpoint: str,
    portal: str,
    fallback_company: str,
) -> tuple[list[Job], int, str | None]:
    soup = bs4_soup(html, scraper="WinTalent")
    total = _legacy_total(soup, portal=portal)
    title = _clean_text(soup.title.get_text(" ", strip=True)) if soup.title else None
    page_company = _clean_legacy_company(title)
    company = fallback_company or page_company or portal
    jobs: list[Job] = []
    for link in soup.select("a[href*='postIdEnc=']"):
        href = _clean_text(link.get("href"))
        if href is None:
            continue
        parsed_href = urlparse(urljoin(endpoint, href))
        query = parse_qs(parsed_href.query)
        raw_post_id = query.get("postIdEnc", [None])[0]
        if raw_post_id is None:
            continue
        post_id = _required_post_id(raw_post_id, portal=portal)
        title_text = (
            _clean_text(link.get("title"))
            or _clean_text(link.get_text(" ", strip=True))
        )
        if title_text is None:
            raise ScraperError(
                f"WinTalent legacy ({portal}) job {post_id} has no title"
            )
        row = link.find_parent("tr")
        fields = _legacy_row_fields(row)
        canonical_url = parsed_href.geturl()
        location = (
            fields.get("工作地点")
            or fields.get("工作地")
            or fields.get("地点")
        )
        country_iso, region = _location_geography(location)
        jobs.append(
            Job(
                url=canonical_url,
                title=title_text,
                company=company,
                ats_type=ATSType.WINTALENT,
                ats_id=f"legacy:{urlparse(portal).path}:{post_id}",
                location=location,
                country_iso=country_iso,
                region=region,
                department=(
                    fields.get("所属机构")
                    or fields.get("招聘单位")
                    or fields.get("部门")
                ),
                apply_url=canonical_url,
                posted_at=_parse_china_date(
                    fields.get("发布时间")
                    or fields.get("发布日期")
                ),
                fetched_at=datetime.now(UTC),
                raw={
                    "variant": "legacy",
                    "portal_url": portal,
                    "post_id_enc": post_id,
                    "recruit_type": _clean_text(query.get("recruitType", [None])[0]),
                    "head_count": fields.get("招聘人数"),
                    "fields": fields,
                },
            )
        )
    return jobs, total, page_company


def _legacy_row_fields(row: Any) -> dict[str, str]:
    if row is None:
        return {}
    table = row.find_parent("table")
    headers = [
        _clean_text(header.get_text(" ", strip=True)) or ""
        for header in table.select("tr th")
    ] if table is not None else []
    values = [
        _clean_text(cell.get_text(" ", strip=True)) or ""
        for cell in row.find_all("td", recursive=False)
    ]
    if headers and len(headers) == len(values):
        return {
            header: value
            for header, value in zip(headers, values, strict=True)
            if header and value
        }
    return {}


def _required_post_id(value: object, *, portal: str) -> str:
    post_id = _clean_text(value)
    if post_id is None or not _POST_ID_RE.fullmatch(post_id):
        raise ScraperError(
            f"WinTalent ({portal}) returned malformed post ID {value!r}"
        )
    return post_id


def _required_text(
    value: object,
    *,
    field: str,
    portal: str,
) -> str:
    cleaned = _clean_text(value)
    if cleaned is None:
        raise ScraperError(
            f"WinTalent ({portal}) returned no {field}"
        )
    return cleaned


def _required_nonnegative_int(
    value: object,
    *,
    field: str,
    portal: str,
) -> int:
    parsed = _coerce_int(value)
    if parsed is None or parsed < 0:
        raise ScraperError(
            f"WinTalent ({portal}) returned malformed {field}={value!r}"
        )
    return parsed


def _required_positive_int(
    value: object,
    *,
    field: str,
    portal: str,
) -> int:
    parsed = _coerce_int(value)
    if parsed is None or parsed <= 0:
        raise ScraperError(
            f"WinTalent ({portal}) returned malformed {field}={value!r}"
        )
    return parsed


def _coerce_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    text = bs4_soup(str(value), scraper="WinTalent").get_text(
        " ",
        strip=True,
    )
    normalized = re.sub(r"\s+", " ", text).strip()
    return normalized or None


def _clean_multiline(value: object) -> str | None:
    if value is None:
        return None
    text = bs4_soup(str(value), scraper="WinTalent").get_text(
        "\n",
        strip=True,
    )
    lines = [
        re.sub(r"[^\S\r\n]+", " ", line).strip()
        for line in text.splitlines()
    ]
    normalized = "\n".join(line for line in lines if line)
    return normalized or None


def _join_sections(*sections: tuple[str, object]) -> str | None:
    rendered = [
        f"{heading}\n{body}"
        for heading, value in sections
        if (body := _clean_multiline(value)) is not None
    ]
    return "\n\n".join(rendered) or None


def _employment_type(work_type: str | None) -> EmploymentType | None:
    """The employment type named by the portal's own work-type field.

    A value that names two types ("全职/实习") gives none; ``commitment``
    keeps the value as the portal wrote it. The title is not read.
    """
    normalized = (work_type or "").casefold()
    found = {
        employment_type
        for pattern, employment_type in _EMPLOYMENT_TYPES
        if pattern.search(normalized)
    }
    return found.pop() if len(found) == 1 else None


def _location_geography(
    location: str | None,
) -> tuple[str | None, str | None]:
    """The country of a job, when every place it lists is in the same one."""
    if location is None:
        return None, None
    countries: set[str] = set()
    for part in re.split(r"[、,，;/]+", location):
        # "深圳市-南山区": the first level decides.
        name = part.strip().split("-", 1)[0].strip()
        if not name:
            continue
        country = _PLACE_COUNTRY.get(name)
        if country is None:
            return None, None
        countries.add(country)
    if len(countries) != 1:
        return None, None
    return countries.pop(), "Asia"


def _parse_china_datetime(value: object) -> datetime | None:
    cleaned = _clean_text(value)
    if cleaned is None:
        return None
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(cleaned, pattern).replace(
                tzinfo=_CHINA_TIME
            )
        except ValueError:
            continue
        return parsed.astimezone(UTC)
    return None


def _parse_china_date(value: str | None) -> datetime | None:
    return _parse_china_datetime(value)


def _clean_legacy_company(value: str | None) -> str | None:
    cleaned = _clean_text(value)
    if cleaned is None:
        return None
    company = _RECRUIT_SUFFIX_RE.sub("", cleaned).strip(" -_|")
    return company or None
