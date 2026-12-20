# Job schema

Every row in the published `jobs.csv` / `jobs.parquet` files (and every
`Job` instance the scrapers produce) is one job posting in this shape.
Field names are part of the public contract — renames are a breaking
change.

This doc mirrors the [`Job` Pydantic model in
`src/ats_scrapers/models.py`](../src/ats_scrapers/models.py). When the two drift,
the Pydantic descriptions are the source of truth; please update both.

---

## At a glance

| Group | Fields |
|---|---|
| **Identity** | `global_id`, `uuid`, `url`, `title`, `company`, `ats_type`, `ats_id` |
| **Location** | `location`, `country_iso`, `region`, `lat`, `lon`, `is_remote`, `locations`, `workplace_type`, `nuts_code`¹ |
| **Compensation** | `salary_currency`, `salary_period`, `salary_summary`, `salary_min`, `salary_max`, `compensation_components` |
| **Classification** | `experience`, `employment_type`, `department`, `team`, `requisition_id`, `apply_url`, `company_website`, `commitment`, `workload_percentages`, `job_category`, `engagement_type`, `education_requirements`, `skill_requirements` |
| **Content & timing** | `description`, `posted_at`, `source_created_at`, `source_updated_at`, `fetched_at`, `application_deadline`, `language`, `is_stale`¹ |
| **Provider overflow** | `raw` |

The library model has 42 fields. Published files can carry a subset of these
columns; `Client.load()` adds the missing ones as nulls. ¹ Published files
only: the publisher adds `is_stale` and `nuts_code`.

> **Heuristic vs LLM split.** The publisher's hardcoded inference is
> intentionally narrow: title-only `is_remote` (returns `True` or
> `None`, never `False`), tight-regex `salary_min`/`salary_max`
> parsing of `salary_summary`, and ATS-specific employment-type label
> maps. Anything that requires reading prose — figuring out a country
> from a free-form location string, parsing nuanced remote phrasing
> from a description — is left to the downstream LLM enrichment
> pipeline. Lots of these fields land as `None` when the ATS doesn't
> ship them structured; the LLM pass fills the gap.

---

## Identity

### `global_id` &nbsp;`str` &nbsp;*(derived)*

Globally unique identifier for the posting, formatted as
`{ats_type}:{ats_id}` when both are present, or `{ats_type}:{board}:{ats_id}`
for the providers whose ids repeat across employers.

- **Examples:** `ashby:engineer-2026`,
  `workday:acme.wd1.myworkdayjobs.com/job/USA/Engineer_R-1`, `greenhouse:6849563`,
  `icims:careers-acme.icims.com:6983`, `taleo:phg.tbe.taleo.net/COMACOUN:7371`.
- **Board:** Avature, BambooHR, Beisen, Cornerstone, Eightfold, iCIMS,
  Jobvite, Personio, Phenom, Recruiterflow, SuccessFactors and Taleo number jobs per
  employer, so the same `ats_id` belongs to several employers. Their
  `global_id` carries the board read from `url`: its host (without `www.`),
  plus the `org` parameter on Taleo Business Edition and the company path on
  Jobvite and Recruiterflow, whose hosts are shared. The same requisition
  listed on two career sites of one employer keeps one `global_id`.
- **Separator:** `:`. Split on the **first** colon only and treat the rest
  as opaque: the board and `ats_id` may contain colons.
- **Fallback:** when `ats_id` is missing, empty after whitespace strip,
  or contains control characters (`\n` / `\t` / `\0`), `global_id`
  becomes a fresh UUID4 string and the offending row is logged with an
  ERROR. This keeps the scrape moving instead of crashing on bad data;
  the responsible scraper still gets flagged in the logs.
- **Don't pass it manually.** A `model_validator` computes it from
  `ats_type` + `ats_id` (+ `url` for the providers above), overwriting any
  value you supplied.

### `uuid` &nbsp;`str | None`

UUIDv7 the hosted dataset gives a posting the first time it publishes it,
kept for as long as the posting keeps its `global_id`. Its timestamp is that
first publication. `None` on jobs read with a scraper.
- **Case is preserved.** Workday's `R0136150` ≠ `r0136150` — collapsing
  case would risk merging legitimately distinct postings.

### `url` &nbsp;`HttpUrl` &nbsp;*(required)*

Public posting URL on the ATS. Always present. The primary stable
identifier consumers should use to deduplicate or link to the live
page.

### `title` &nbsp;`str` &nbsp;*(required)*

Free-form job title as posted. Examples: `Senior Software Engineer,
Reality Labs`, `Engenheiro QA Python`. May contain spaces, punctuation,
or non-ASCII characters.

### `company` &nbsp;`str` &nbsp;*(required)*

Display name of the hiring employer. **Distinct from `ats_id`,** which
identifies the posting within its source (for example, an Ashby UUID or
Greenhouse numeric job id). Do not use `company` as a posting identifier;
use `global_id` instead. For cross-ATS matching, combine normalized company
data with `requisition_id` when both rows provide it.

### `ats_type` &nbsp;`ATSType` &nbsp;*(required)*

Which ATS platform or job source serves this posting. Determines which
adapter produced the row and what shape `ats_id` takes. See the `ATSType`
enum in `src/ats_scrapers/models.py` for the known library sources.

### `ats_id` &nbsp;`str | None` &nbsp;*(optional, defensive)*

Per-ATS identifier. Unique within `ats_type` but not globally — use
`global_id` for that. Form depends on the ATS:

| ATS | Typical `ats_id` |
|---|---|
| Greenhouse | numeric: `"6849563"` |
| Workday | tenant host and posting path, career site left out: `"acme.wd1.myworkdayjobs.com/job/USA/Engineer_R-1"` |
| Lever | UUID: `"62a8c1f4-..."` |
| iCIMS | dash-separated: `"job-2026-04-eng"` |
| Bundesagentur | hex hash |
| Apple | numeric (occasionally trail-spaced) |

Optional only as a defensive type — every scraper should set it. When
null, empty, or malformed, `global_id` falls back to a UUID4 and an
ERROR is logged.

---

## Location

Three fields describe where a job is:

- `locations` lists each place in structured form, when the source gives
  its places that way.
- `location` is the same places as text, for people and text search.
- `country_iso` is the country of the job's primary place.

When a posting lists several places, `location` names each of them, so a
text search finds every place; the one exception is the Workable widget,
which names only the first place of each row it lists. Use `locations` to
read the places one by one, and `location` when `locations` is null.

### `location` &nbsp;`str | None`

Every advertised place as text. Examples: `Paris, France`, `Remote — US`,
`Berlin or Remote`. For a posting with several places, the source's own
text comes first, followed by each place from `locations` that it does not
name yet, joined with `; `. Workday, Workable and Bundesagentur join with
` | `, Ninehire with `, `. A single place often holds commas itself
(`Toronto, ON, Canada`), so do not split on commas. A rollup such as
`3 Locations` stays only when the source does not say which places it
stands for.

In the published files:

- Parts that only say the place is unknown (`N/A`, `UN SPECIFIED`,
  `(not specified)`) are dropped; a location left empty is null.
- EURES gives only a NUTS region, never a city. Its jobs carry the region,
  the region above it and the country (`Loire-Atlantique, Pays de la Loire,
  France`), with the code in `nuts_code`.

### `nuts_code` &nbsp;`str | None` &nbsp;*(published files only)*

EURES only. The NUTS region codes the source gave, joined with `, `
(`FRG01`, `DE134, DE133`), or the country code when it gave no region
(`HR`). Eurostat writes Greece `EL` and the United Kingdom `UK`.

### `country_iso` &nbsp;`str | None`

ISO 3166-1 alpha-2 country code, always two upper-case letters: `US`,
`FR`, `DE`, `BR`, `JP`, `IN`. `UK` is written `GB` and `EL` is written
`GR`. A scraper that reads a country for the whole job sets it; otherwise it
is the country of the job's primary place, the place `locations` marks with
`is_primary`. A source that marks no place gives the first country its places
name. A posting in several countries carries the other countries in
`locations`. Null when the primary place has no country, even if another
place has one; the enrichment pass may then read it from the `location` text.

### `region` &nbsp;`str | None`

Continent the role lives on, when known. One of:

- `Europe`
- `North America`
- `South America`
- `Asia`
- `Africa`
- `Oceania`
- `Antarctica` (theoretical)

Coarser than `country_iso` so consumers can group EMEA / APAC without
juggling country lists. Sub-national entities (US states, German
Bundesländer, Indian states) are *not* stored here — they live in
`location` text.

### `lat`, `lon` &nbsp;`float | None`

WGS-84 geocoded coordinates when the ATS provides them (rare — most
don't). Not derived from `location` text. A future geocoding service
is expected to fill these for rows where the scraper leaves them
`None`.

### `is_remote` &nbsp;`bool | None`

Whether the role can be performed remotely.

- Set by the scraper when the ATS exposes a flag (e.g. Lever's
  `workplaceType`).
- Otherwise narrowly inferred from the **title** at publish time by
  `ats_scrapers.enrichment.infer_is_remote` — that heuristic only ever
  returns `True` (never `False`), since the absence of a remote
  keyword in the title is **not** evidence the role is on-site.
- `None` means we genuinely don't know. LLM-based enrichment
  downstream is expected to fill the rest from the full posting
  context.

---

## Compensation

Salary fields work together: `salary_currency` + `salary_period` are
metadata, `salary_min`/`salary_max` are the structured numeric range,
`salary_summary` is the original string the ATS displays. When the ATS
ships only the summary string, `salary_min`/`salary_max` are derived
via `ats_scrapers.enrichment.parse_salary_range` at publish time.

### `salary_currency` &nbsp;`str | None`

ISO 4217 currency code (`USD`, `EUR`, `GBP`, `BRL`, …). `None` when no
salary is exposed OR when the salary is present only as untyped free
text.

### `salary_period` &nbsp;`Literal["HOUR", "DAY", "WEEK", "MONTH", "YEAR"] | None`

Period the salary applies to. `YEAR` is the most common; `HOUR` shows
up on hourly/contractor postings.

### `salary_summary` &nbsp;`str | None`

Original salary string as the ATS displays it.

- `"$120K – $160K"`
- `"45.000 € / Jahr"`
- `"up to £80k"`
- `"R$3.000 - R$5.000"`

### `salary_min`, `salary_max` &nbsp;`float | None`

Lower / upper bounds in `salary_currency`. Either set directly by the
scraper from a structured ATS field, or derived from `salary_summary`.

---

## Classification

### Structured pay and classification fields

| Field | Public representation and meaning |
|---|---|
| `compensation_components` | List of components with `kind`, `source_label`, `unit`, `currency`, `period`, `minimum`, `maximum`, `tier` and `summary`. Units are `money`, `percent` (10 means 10%) or `shares`. For example, an equity grant may specify shares or a cash valuation. Pay periods use `HOUR`, `DAY`, `WEEK`, `MONTH` or `YEAR`. An explicit zero is a value. |
| `workload_percentages` | An object with either discrete `values` or inclusive `minimum` and/or `maximum`, from 0 to 100. `{"values":[80,100]}` offers two rates. `{"minimum":80,"maximum":100}` covers the interval. |
| `job_category` | Category label supplied by the source, such as `Software Engineering`. A missing category is null. |
| `engagement_type` | Source-reported contractual arrangement. Values are `permanent`, `fixed_term`, `independent_contractor`, `temporary`, `apprenticeship` or `internship`. A permanent role can have part-time hours. |
| `education_requirements` | List of qualifications with the original `label` and a `requirement` level. `required` is mandatory, `preferred` is an advantage, `optional` is expressly optional, and `unspecified` means the source lists it without a priority. |
| `skill_requirements` | Skills listed by the source. Each has a `label` and the same `requirement` levels as education. |
| `workplace_type` | Source-stated attendance arrangement. Values are `onsite`, `hybrid`, `remote` and `onsite_or_remote`. |
| `locations` | Every advertised place of work, in source order, set when the source lists its places in structured form. Each has a `label` and may supply `city`, administrative `region` (state or province), `country_iso` and `is_primary`. A rollup such as `3 Locations` or a work mode alone such as `Remote` is never an entry. With several places, each label is also named in `location`. |

Nested fields use JSON in CSV and native lists or structs in Parquet.
Missing source evidence yields null. An empty list records an explicitly empty
collection where the source gives it that meaning. Previously exported files
may lack these columns entirely.

### `experience` &nbsp;`int | None`

Required years of experience as an integer when the ATS exposes a
structured value. `None` when missing or only described in prose
("3+ years", "Senior").

### `employment_type` &nbsp;`Literal["FULL_TIME", "PART_TIME", "CONTRACT", "INTERN", "TEMPORARY"] | None`

**Normalized** employment type. Cross-ATS comparable — use this for
filtering. The ATS-specific raw label lives in `commitment`.

### `department`, `team` &nbsp;`str | None`

`department` is the high-level org grouping (`Engineering`, `Sales`,
`Marketing`, …). `team` is the finer-grained sub-team / squad
(`Reality Labs`, `Payments Infra`, …). Often `team` is empty even when
`department` is set.

### `requisition_id` &nbsp;`str | None`

**Employer-internal** requisition identifier (Greenhouse
`requisition_id`, a Workday bullet field only when it is embedded in
the canonical posting path, Lever's private id, Bundesagentur `hashId`).

Distinct from `ats_id` which is **platform-side**. The same role
mirrored on two different ATSes shares the same `requisition_id` but
has two different `ats_id` — strong cross-ATS dedup signal:

```
Greenhouse @ Anthropic   ats_id="6849563"        requisition_id="ENG-2026-184"
Eightfold (same job)     ats_id="62a8c1f4..."    requisition_id="ENG-2026-184"  ← same
```

### `apply_url` &nbsp;`HttpUrl | None`

Direct application URL when **distinct from** the posting `url`. Some
ATSes redirect to a separate apply destination — Workable's widget,
Bundesagentur's external boards, YC's `workatastartup.com`.

### `company_website` &nbsp;`HttpUrl | None`

The employer's own website as its board links it: the board's logo or
website link, or a website field in the board's data. Set by JOIN
(`company.url`), JazzHR (the listing's JSON-LD `Organization.url`),
Eightfold (the company domain the board answers for), Ashby
(`organization.publicWebsite`), and, when descriptions are fetched, Breezy
(the header website button) and iCIMS (`hiringOrganization.sameAs`). JOIN,
JazzHR, Eightfold and Ashby set it on every job of a board; Breezy and iCIMS
on each job whose page was read.

Only an http(s) link to a named public host is kept: a link to an ATS, a job
board, a social profile, a link shortener, an IP address or an internal name
is dropped. A link without a scheme gets `https://` and the fragment goes;
the path is kept, so the value can be a careers page of the employer's site
(`https://mubi.com/jobs`).

### `commitment` &nbsp;`str | None`

Free-form commitment label as posted by the ATS. Distinct from
`employment_type` which is the normalized enum:

| Source | `commitment` | `employment_type` |
|---|---|---|
| Lever (FR) | `"CDI"` | `"FULL_TIME"` |
| Lever (EN) | `"Full-time, 40h"` | `"FULL_TIME"` |
| Bundesagentur | `"Vollzeit, 38 h/Woche"` | `"FULL_TIME"` |
| Arbetsförmedlingen | `"Heltid"` | `"FULL_TIME"` |
| Workable | `"Contractor — 6 mois"` | `"CONTRACT"` |
| Mercor | `"32h/week"` | `null` (no clean type) |

Use `commitment` to preserve language, hours, and contract granularity
the enum loses.

---

## Content & timing

### `description` &nbsp;`str | None`

Plain-text job description. HTML and Markdown are stripped to text.
Truncated to ~10 kB when the source exceeds it.

### `posted_at` &nbsp;`datetime | None`

When the ATS reports the posting was first published. UTC. `None` when
the ATS doesn't expose this — common on aggregator sites and some
legacy ATSes.

### `source_created_at` and `source_updated_at` &nbsp;`datetime | None`

These fields describe creation and last modification of the posting record
at its source. The record may exist before its first public listing
(`posted_at`). Adapters normalize source instants to UTC when the offset or
source time zone is known. The SDK returns null for a missing or ambiguous source timestamp.

### `fetched_at` &nbsp;`datetime | None`

When ats-scrapers last saw this posting. UTC.

### `is_stale` &nbsp;`bool | None` &nbsp;*(published files only)*

`True` when the job was not on its board at its source's latest read: the
row was kept from an earlier read while the board failed, came back empty or
answered "not found" (its `fetched_at` is more than 26 hours older than the
source's newest row), or the source was not read for 72 hours before the
snapshot. The posting date does not count: a job still listed is not stale,
however old its posting. Null without `fetched_at`. To keep only jobs seen
lately, keep rows where `is_stale` is not `True` (`is_stale IS NOT TRUE` in
SQL); to drop old postings, filter on `posted_at`.

### `application_deadline` &nbsp;`datetime | None`

Source-provided date after which the posting should no longer be treated
as open. Examples: SuccessFactors `g:expiration_date` (Google Merchant
namespace), schema.org JobPosting `validThrough`. It may be an
employer-stated application deadline or a platform-generated validity
horizon. Parsed as ISO-8601 via `datetime.fromisoformat` (date-only
`YYYY-MM-DD` or a full datetime, optionally ending in `Z`).

The timezone depends on what the source ships: values that carry an
offset or `Z` are preserved as timezone-aware (e.g. `Z` → UTC-aware),
while **date-only values parse to a timezone-naive** datetime (`00:00`
local, no offset). Consumers should not assume the value is always UTC.

`None` when the source does not provide an explicit deadline — it is
**never** inferred from `posted_at`, `fetched_at`, or any arbitrary
number of days.

### `language` &nbsp;`str | None`

ISO 639-1 lowercase 2-letter code for the language of the **listing
itself**: `en`, `fr`, `de`, `pt`, `es`, `ja`, … Set by the scraper
when the source ATS exposes a locale (Lever's locale path,
Bundesagentur's `sprache`, EURES `language`, Welcome to the Jungle's
locale prefix). Otherwise `None` and LLM enrichment downstream fills
it from `title` / `description`.

Distinct from any "required language" the role itself might want for
the work — that lives in `description` and is out of scope for the
canonical schema.

---

## Provider-specific overflow

### `raw` &nbsp;`dict[str, object] | None`

ATS-specific fields the canonical schema can't represent — kept
verbatim. Examples:

| ATS | Typical `raw` keys |
|---|---|
| Greenhouse | `metadata` (custom fields) |
| Bundesagentur | `arbeitszeit`, `branche`, `befristung` |
| Lever | `categories`, `tags` |
| Programathor | `skills`, `company_type`, `salary_text` |
| Personio | `subcompany`, `office`, `occupationCategory` |

Keep small (~5 kB serialized). Pre-strip large nested objects, raw
HTML, full job descriptions (those go in `description`). Serialized as
a JSON string in CSV exports, native dict in parquet.

---

## Frequently confused

**`ats_id` vs `requisition_id` vs `global_id`** —
- `ats_id` is the ATS-platform's internal id (different per platform).
- `requisition_id` is the *employer's* internal id (same across
  platforms when one job is mirrored on multiple ATSes).
- `global_id` is ats-scrapers's `{ats_type}:{ats_id}` composite (with the
  board for providers whose ids repeat across employers), the unique
  identifier for the row in the dataset.

**`employment_type` vs `commitment`** —
- `employment_type` is a 5-value enum (full-time / part-time /
  contract / intern / temporary). Filter on this.
- `commitment` is the raw ATS string (`"CDI"`, `"Heltid"`,
  `"32h/week"`). Display this.

**`is_remote` and `salary_min/max` are sometimes derived** —
the publisher fills them from `title` text (narrow, title-only) and
`salary_summary` when the ATS doesn't ship them structured. The CSV
/ parquet doesn't distinguish derived from source-provided values;
if you need to tell them apart, look at the raw ATS payload via
`raw`.
