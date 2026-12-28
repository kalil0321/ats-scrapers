<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/assets/banner-dark.png">
    <img src="https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/assets/banner-light.png" alt="ats-scrapers by Stapply. Open job data, straight from the ATS.">
  </picture>
</p>

<p align="center">
  One Python library for job postings from as many sources as possible: ATS platforms,
  company career sites and public job services. We keep the scrapers working and publish
  everything they collect as a free dataset. Part of <a href="https://stapply.ai">Stapply</a>.
</p>

<p align="center">
  <a href="https://data.stapply.ai">Browse the data</a> ·
  <a href="https://github.com/kalil0321/ats-scrapers/blob/main/docs/JOB_SCHEMA.md">Job schema</a> ·
  <a href="https://www.stapply.ai/api?utm_source=readme">Jobs API</a>
</p>

<p align="center">
  <a href="https://storage.stapply.ai/jobs/v1/manifest.json"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fstorage.stapply.ai%2Fjobs%2Fv1%2Fmanifest.json&query=%24.stats.total_jobs&label=live%20jobs&color=3b82f6&cacheSeconds=300" alt="Live jobs"></a>
  <a href="https://storage.stapply.ai/jobs/v1/manifest.json"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fstorage.stapply.ai%2Fjobs%2Fv1%2Fmanifest.json&query=%24.stats.total_companies&label=companies&color=3b82f6&cacheSeconds=300" alt="Companies"></a>
  <a href="https://storage.stapply.ai/jobs/v1/manifest.json"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fstorage.stapply.ai%2Fjobs%2Fv1%2Fmanifest.json&query=%24.stats.ats_count&label=sources&color=3b82f6&cacheSeconds=300" alt="Sources"></a>
  <a href="https://storage.stapply.ai/jobs/v1/manifest.json"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fstorage.stapply.ai%2Fjobs%2Fv1%2Fmanifest.json&query=%24.generated_at&label=snapshot&color=3b82f6&cacheSeconds=300" alt="Dataset snapshot"></a>
  <a href="https://pypi.org/project/ats-scrapers/"><img src="https://img.shields.io/pypi/v/ats-scrapers?color=3b82f6" alt="PyPI version"></a>
  <a href="https://pypi.org/project/ats-scrapers/"><img src="https://img.shields.io/pypi/pyversions/ats-scrapers" alt="Python versions"></a>
  <a href="https://github.com/kalil0321/ats-scrapers/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-3fb950" alt="License: MIT"></a>
  <a href="https://www.stapply.ai/terms#dataset"><img src="https://img.shields.io/badge/data-CC0%201.0%20except%20posting%20text-3fb950" alt="Dataset: CC0 1.0, except the text of the postings"></a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/assets/demo-dark.gif">
    <img src="https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/assets/demo.gif" alt="The sources ats-scrapers covers, get_scraper_for_url on eight real careers pages, and search() for engineering jobs in Zurich">
  </picture>
</p>

## Why ats-scrapers

- **As many sources as possible.** Workday, Greenhouse, Lever, Ashby,
  SmartRecruiters, iCIMS and dozens of other ATS platforms, plus company career
  sites and public employment services. New sources are added regularly.
- **Maintained for you.** Career sites change their APIs without notice. The
  scrapers get fixed here, so your code doesn't have to chase every change.
- **One `Job` model.** Every source returns the same fields, and
  provider-specific extras stay in `raw`. See the
  [job schema](https://github.com/kalil0321/ats-scrapers/blob/main/docs/JOB_SCHEMA.md).
- **Free and open.** The library is MIT, and the hosted dataset needs no API
  key or account.

## Install

```bash
pip install ats-scrapers
```

The package is imported as `ats_scrapers`. Optional extras add only what you
need:

```bash
pip install "ats-scrapers[parquet]"        # query the full Parquet snapshot
pip install "ats-scrapers[scrapers]"       # run the scraper library
pip install "ats-scrapers[cloud-browser]"  # rent a browser for pages that need one
pip install "ats-scrapers[all]"            # install every runtime extra
```

## Scrape any careers page

You don't need to know which ATS a company uses. Paste its careers URL:

```python
from ats_scrapers import get_scraper_for_url

scraper = get_scraper_for_url("https://jobs.ashbyhq.com/openai")
jobs = scraper.fetch()
```

Or look it up by name in the hosted companies directory:

```python
from ats_scrapers import find_company, scraper_for

row = find_company("openai").iloc[0]   # ats="ashby", slug="openai", url=...
jobs = scraper_for(row).fetch()
```

`scraper_for` takes any row of the directory or of an `ats-companies/*.csv`
file and gives its scraper what it reads: the slug for most sources, the
board's address for Oracle, Workday, SuccessFactors and a few others.

Scraper classes are also available directly:

```python
from ats_scrapers.scrapers import GreenhouseScraper

jobs = GreenhouseScraper("anthropic").fetch()
```

Scrapers are async-first. In async code, or for concurrency, use
`await scraper.afetch()`. The sync `fetch()` also works inside a running event
loop (Jupyter, FastAPI) by running on a worker thread.

For HTTP requests, use `local:<ip>` in `proxy` or `retry_routes` to connect
directly from a local IPv4 or IPv6 address (for example, `local:2001:db8::1`).
Browsers skip these routes.

**Pages that need a browser.** A few Avature boards refuse every HTTP client
and raise `ScraperError`. To read them, pass a `cloud_browser`. Browserbase,
Browser Use, Kernel and Notte work out of the box with your own API key
(`pip install "ats-scrapers[scrapers,cloud-browser]"`):

```python
from ats_scrapers import get_scraper_for_url
from ats_scrapers.cloud_browser import BrowserbaseBrowser

# The key defaults to BROWSERBASE_API_KEY. BrowserUseBrowser, KernelBrowser
# and NotteBrowser read BROWSER_USE_API_KEY, KERNEL_API_KEY and NOTTE_API_KEY.
with BrowserbaseBrowser() as browser:
    scraper = get_scraper_for_url("https://acme.avature.net/careers", cloud_browser=browser)
    jobs = scraper.fetch()
```

The session starts on the first page a scraper cannot read and is stopped when
the block ends (`async with` and `aclose()` work too); `session_options` is
sent as the provider's session settings. `CloakBrowserBrowser("http://user:pass@host:port")`
runs a stealth Chromium on your machine through that proxy instead, with no
account. For any other browser, subclass
`CloudBrowser` and implement `async def render(self, url) -> RenderedPage`.

## Search the jobs we already scraped

```python
from ats_scrapers import search

# Per-source searches work with the base install.
jobs = search(
    query="machine learning engineer",
    location="Paris",
    ats="greenhouse",
    limit=100,
)

# The result is a pandas DataFrame.
print(jobs[["company", "title", "location", "apply_url"]])
```

Without `ats=`, `search()` downloads the full snapshot and loads it into
memory: over 2 GB with the `parquet` extra, and the much larger CSV without
it. For one-off questions across every source, the DuckDB query below is
faster.

```python
from ats_scrapers import search

jobs = search(query="data engineer", remote=True, salary_min=80_000)
```

## Other ways to get the data

**Browse it** at [data.stapply.ai](https://data.stapply.ai), no setup needed.

**Query it with [DuckDB](https://duckdb.org)** without downloading the
snapshot. DuckDB fetches only the parts of the hosted Parquet file that the
query needs:

```bash
duckdb -c "SELECT company, title, location, apply_url
  FROM 'https://storage.stapply.ai/jobs/v1/all.parquet'
  WHERE title ILIKE '%machine learning%' AND location ILIKE '%paris%'
  LIMIT 20"
```

**Download it.** The [manifest](https://storage.stapply.ai/jobs/v1/manifest.json)
lists the full snapshot and every per-source slice as Parquet and CSV, with
row counts, sizes and checksums.

## Sources

The package ships scrapers for Workday, Greenhouse, Lever, Ashby,
SmartRecruiters, SuccessFactors, Oracle, iCIMS, Workable, Personio and many
more, plus company career sites and public employment services.

<details>
<summary>All sources with a scraper</summary>

**ATS platforms:** ADP Workforce Now, ApplicantPro, ApplicantStack, Apploi, Ashby, Avature, BambooHR, Betterteam, BITE,
Bizneo, BrassRing, Breezy HR, CareerPlug, CATS, Cegid Talentsoft, ClearCompany, Comeet, concludis, Cornerstone, coveto,
Dayforce, d.vinci, Eightfold, Emply, Frontline AppliTrack, Gem, GR8 People, Greenhouse, Gusto, Hireology, HireTrue, HiringThing, Homerun,
iCIMS, iCIMS Jibe, isolved Hire, JazzHR, Jobtoolz, Jobvite, JOIN, Lever, Manatal, Oracle Recruiting,
PageUp, Paradox, Paradox Olivia job lists, Paycom, Paycor Recruiting, Paylocity, PeopleAdmin, Personio, Phenom, Pinpoint, Radancy TalentBrew,
ReachMee, Recruitee, Recruiterbox, Recruiterflow, rexx, Rippling, SmartRecruiters, Softgarden, SuccessFactors,
Taleo Business Edition, Taleo Enterprise, Teamtailor, UKG Pro, Varbi, Workable,
Workday, Zoho Recruit.

**Regional hiring platforms:** Beisen, Beisen (legacy), Darwinbox, Feishu Hire,
Greeting, Gupy, HERP Hire, HRMOS, Keka, Moka, Ninehire, onapply, onlyfy, Pandapé,
Talentio, Wanted, Wantedly, WinTalent.

**Company career sites:** Amazon, Apple, Bending Spoons, ByteDance, Google, JD.com,
Magnit, Meta, Ping An, Shopify, Tesla, TikTok, Uber, and other employers' own sites whose sitemaps
list job pages with schema.org JobPosting data (`career_site`).

**Public employment services:** Arbetsförmedlingen, Bundesagentur für Arbeit, EdJoin,
EURES, Job Bank Canada, MyCareersFuture, TaiwanJobs, Teaching Vacancies, USAJOBS.

**Job boards:** BrighterMonday, Built In, Emploitic, Get on Board, InfoJobs,
Jobberman, jobs.ch, Jobs.cz, Manfred, Mercor, ProgramaThor, Remote OK, SEEK,
The Hub, We Work Remotely, Welcome to the Jungle, Wellfound, Workable Jobs,
Y Combinator.

</details>

The hosted dataset and the package are versioned separately, so the dataset
can include a source before this package ships its scraper. `search()` returns
those rows either way. To list the sources in the dataset and keep only the
ones you can scrape yourself:

```python
from ats_scrapers import list_ats
from ats_scrapers.scrapers import ScraperRegistry

scrapeable = [a for a in list_ats() if ScraperRegistry.has_scraper(a)]
```

## Stapply Jobs API

A paid API on top of the free dataset, for when downloading the full snapshot
every day is more than you need:

- **Changes:** the jobs opened, updated, closing (no longer listed, being
  checked), closed or reopened since your last call (`GET /v1/changes`), each
  with the job as it is now, or `null` once Stapply no longer keeps it.
- **Search:** jobs by keyword or with filters (country, company, source,
  workplace, salary, technologies), without a download.
- **Companies:** each employer's website, careers page and career sites, with
  the ATS behind each, and its open jobs.

A job's `id` is the `uuid` column of the free files. You pay per result:
1 credit per job, company or change returned. A personal account starts with
1,000 free credits, then prepaid packs start at $20 for 20,000 credits.

[Docs](https://docs.stapply.ai) · [Pricing](https://docs.stapply.ai/pricing) · [Get a key](https://dashboard.stapply.ai)

The library, the snapshot and the company lists stay free. What you'd want
from the API is discussed in
[#314](https://github.com/kalil0321/ats-scrapers/issues/314).

## Contributing

Contributions can add a source, improve an existing scraper, or add companies
to the CSV inventories in
[`ats-companies/`](https://github.com/kalil0321/ats-scrapers/tree/main/ats-companies).
The scraper API is intentionally small: subclass `BaseScraper`, set `ats`, and
implement `async def afetch()` using `self.make_fetcher()` for HTTP, which
handles retries, backoff and error mapping. See
`src/ats_scrapers/scrapers/greenhouse.py` for a compact reference and the `Job`
model in `src/ats_scrapers/models.py` for the schema you populate.

```bash
git clone https://github.com/kalil0321/ats-scrapers
cd ats-scrapers
uv sync --extra dev
uv run pytest
uv run ruff check .
```

## License

The code is [MIT](https://github.com/kalil0321/ats-scrapers/blob/main/LICENSE).

The rights Stapply holds in the free daily snapshot at
[data.stapply.ai](https://data.stapply.ai) are dedicated to the public domain
under [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/): use them
for anything, including commercial work. Attribution is appreciated, not
required.

The text of the job postings is not under CC0. It belongs to the employers that
wrote it, and Stapply cannot license it: if you republish it, you are
responsible for having the right to. The paid Stapply API is offered under its
own terms. See [stapply.ai/terms](https://www.stapply.ai/terms#dataset).

Two public services release their jobs under an open licence that asks for
credit. Keep it when you reuse their rows:

- `taiwanjobs`: Workforce Development Agency, Ministry of Labor (Taiwan), 2026,
  [台灣就業通網站職缺清單](https://data.gov.tw/dataset/44062), under the
  [Open Government Data License, version 1.0](https://data.gov.tw/license).
- `teaching_vacancies`: Department for Education (England),
  [Teaching Vacancies](https://teaching-vacancies.service.gov.uk). Contains
  public sector information licensed under the
  [Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/).
  Its API terms forbid charging anyone for contacting, interviewing or hiring a
  person who answers one of these listings.

ats-scrapers is built by [Stapply](https://stapply.ai), which also runs
[data.stapply.ai](https://data.stapply.ai).
