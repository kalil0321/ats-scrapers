# Changelog

All notable changes to **ats-scrapers** are documented here. The project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `TalentBrewScraper(read_postings=False)` lists a site whose search is closed
  from its sitemap and country pages without opening its postings. The title
  comes from the link until `get_details` reads the page.
- Conditional listing reads (`validators`) for Breezy, Crelate, Factorial, Gupy,
  Hireology, JobScore, Personio, Pinpoint, Quickin, SmartRecruiters and
  Teamtailor: a board read again unchanged raises `NotModifiedError` instead of
  being read whole. Personio's listing has no `ETag`: its content stands for one.
- `WorkdayScraper(changed_since=..., known_ids=...)` reads all the pages of a
  board that announces fewer postings than the known and new ones together.
  `listing_whole` says whether all of them were found: only then is a known id
  not returned closed. It stays false on a board that reaches the 2,000-result
  cap of a search.
- Quickin career portals (`quickin`) via `api.quickin.io/public`: paginated
  JSON listing with full descriptions, workplace and contract types, employer
  websites, single-job detail reads, and a seed catalogue of 263 live employers.
- Kallidus Recruit career portals (`kallidus`) on `{tenant}.kallidusrecruit.com`:
  vacancy listing and schema.org `JobPosting` JSON-LD extraction (with employer
  websites, locations, and HTML fallback), plus a seed catalogue of 20 live employers.
- Refline Swiss/DACH career portals (`refline`) on `apply.refline.ch`:
  single-source sharded XML sitemaps with schema.org `JobPosting` JSON-LD
  extraction (~115 Swiss/DACH employers), language-variant deduplication,
  employer websites, and closed-posting detection.
- JobScore career portals (`jobscore`) via `careers.jobscore.com/jobs/{slug}/feed.json`:
  single-request JSON feed with full descriptions, structured compensation,
  workplace and employment types, employer websites, single-request detail
  reads, and a seed catalogue of 238 live employers.
- Compleo career portals (`compleo`) on `{slug}.compleo.com.br`: XML sitemap
  listing, schema.org `JobPosting` JSON-LD extraction (with employer websites
  and Brazilian Portuguese contract types), and a seed catalogue of 16 live
  employers.
- Visma EasyCruit career portals (`easycruit`) on `{tenant}.easycruit.com`:
  public XML vacancy feed (`/export/xml/vacancy/list.xml`) with single-vacancy
  XML descriptions (`/export/xml/vacancy/{id}.xml`), multilingual version
  selection, and a seed catalogue of 267 live employers.
- Crelate job portal RSS feeds (`crelate`) at
  `jobs.crelate.com/portal/{org}/rss`: full descriptions, locations,
  requisition numbers, single-request detail/enrichment reads, and a seed
  catalogue of 131 live portals.
- HigherMe retail & hospitality ATS bulk feed (`higherme`) via
  `api.higherme.com/classic/xml/indeed-ats` (~33,000 live postings), with
  streaming XML parsing, full HTML-to-text descriptions, and single-job JSON
  detail refreshes (`api.higherme.com/classic/jobs/{id}`).
- Factorial HR career portals (`factorial`) on `{slug}.factorial.com` /
  `*.factorialhr.*`: sitemap listing, HTML posting metadata and descriptions,
  and a seed catalogue of 63 live employers.
- Eploy career portals (`eploy`) on `{tenant}.eploy.net`: live job list from
  `/live-jobs.xml`, full posting metadata and descriptions from each vacancy
  page, and a seed catalogue of 94 live employers.
- Harri hospitality & retail ATS marketplace (`harri`) via
  `gateway.harri.com/core/api/v1/harri_search/search_jobs`: single-source
  paginated feed with coordinates, structured compensation, and per-posting
  schema.org `JobPosting` JSON-LD descriptions and 410 closed detection.
- Sólides Vagas career portals (`solides`) via `apigw.solides.com.br/jobs/v3`:
  paginated open vacancies with full descriptions, location/coordinates,
  workplace and contract types, structured BRL salary ranges, single-vacancy
  detail reads, and a seed catalogue of 1,012 live employers.
- NEOGOV / GovernmentJobs public-sector RSS job feeds (`neogov`) on
  `governmentjobs.com/SearchEngine/JobsFeed?agency={agency}`, with full
  descriptions (summary, duties, qualifications, supplemental information),
  structured salary ranges, employment types, closing dates, and a seed
  catalogue of 1,586 live US public agencies.
- Traffit public job-post feeds (`traffit`) on `{tenant}.traffit.com/public/job_posts/published`,
  with full HTML sections, structured geolocation (`country_iso`), remote/employment
  fields, direct application-form URLs, and a seed catalogue of 195 live employers.
- rexx systems job portals (`rexx`), on the employer's own host or a
  `*.rexx-systems.com` / `*.rexx-recruitment.com` one: one JSON list request per
  portal, descriptions from each job page's schema.org posting, and a seed
  catalogue of 571 portals.
- Paycor Recruiting (formerly Newton Software) Atom job feeds (`paycor`) on
  `recruitingbypaycor.com/career/CareerAtomFeed.action?clientId={client_id}`,
  with full descriptions, Newton location/department/salary metadata, employer
  website extraction, and a seed catalogue of 2,079 live employers.
- Paradox Olivia job lists (`paradox_olivia`) on
  `olivia.paradox.ai/co/{slug}/jobs`. Each job takes its employer name from
  the catalogue row or `company_name`. The reader skips disabled applications
  and leaves descriptions empty because the list gives only a preview.
- GR8 People career sites (`gr8people`) on `gr8people.com` and `workgr8.com`, with pay, employment type and workplace from the page data on newer sites.
- HireTrue job boards (`hiretrue`).
- ApplicantStack job boards (`applicantstack`) with the crawl delay set by each board's robots.txt.
- Recruiterflow careers pages (`recruiterflow`).
- Apploi (`apploi`) lists every employer's open postings in the sitemap of
  `apply-jobs.apploi.com`. Each posting's page gives its employer, place,
  dates, pay and text in schema.org data.
- Sitemap readers such as `ApploiScraper` can spread posting pages over
  several routes with `proxies=` and pace each route with `pacers=`.
- Gusto hiring boards (`gusto`), on `jobs.gusto.com/boards/{slug}`: every open
  posting of a board with its places, pay and employment type, then each
  posting's page for its text and dates, one request a second as the site's
  robots.txt asks, through httpcloak (the site refuses other clients).
- Betterteam job boards (`betterteam`). One sitemap named in robots.txt lists
  every open posting on every board. The scraper reads each page's JobPosting
  data through httpcloak because the boards block plain HTTP clients. With
  `known`, a posting whose sitemap date is unchanged is reused without a request.
- `WorkdayScraper(proxies=..., pacers=...)` spreads one board's requests over
  several routes, each paced by the pacer at the same place in `pacers` (or by
  `pacer`): a request goes through the route whose pacer would start it first.
  A route refused or failed rests for 30 s while another is free, and the
  request goes again at once through another. `get_description` and
  `get_details` read through the first route.
- EdJoin (`edjoin`), California's school job service. The scraper reads the
  schema.org data on each posting page listed in the sitemap and leaves out
  postings past their closing day.
- Emply career sites (`emply`), on `{tenant}.career.emply.com`: every published
  job with its text, department, place and dates, read page by page from the
  site's own list call once its robots.txt allows it. Open applications and the
  facts a job carries, its contact person among them, are not read.
- concludis job boards (`concludis`), on `{tenant}.concludis.de`: the board's
  list of open jobs, page by page, then each job's page for its employer,
  places, text and dates, once its robots.txt allows both. Both are read as
  the board's embed on the employer's site reads them. Open applications are
  left out.
- Softgarden: career boards on `{tenant}.softgarden.io`, which have no job feed,
  read from their job list and each job's page. Such a board takes its jobs'
  employer name from `company_name`, or else from the page title.
- d.vinci career sites (`dvinci`), on `{tenant}.dvinci-hr.com`,
  `{tenant}.dvinci.de` or the employer's own host: every published job with its
  text, places, salary and dates, read from the site's job list in one request
  once its robots.txt allows it. The contact person a job names is not read.
- Taleo Enterprise: older career sections, whose search page has no portal
  number, read through the page's own pager. A place the pager lists twice for
  a posting is kept once.
- BrassRing Talent Gateway sites (`brassring`): every opening of a site with
  its text, place and last update, read through the search its page runs,
  one request a second.
- BrassRing: sites served on the employer's own domain, whose search page
  moves there from the shared host. A place written country first
  ("United States - New York") gives its country, and a search that lists none
  of the openings its page counts is an error.
- Darwinbox: a tenant's portals other than `main` (`/ms/candidatev2/{portal}`),
  given as `tenant/portal` or the portal's URL. Their jobs link to the portal's
  job page.
- TaiwanJobs (`taiwanjobs`): the job bank of Taiwan's Ministry of Labor, from
  its open data service, text and pay included.
- Teaching Vacancies (`teaching_vacancies`): the Department for Education's jobs
  in England's schools, from its public API.
- Magnit careers scraper: the shop, warehouse and transport jobs of the Russian
  food retailer, with their text, pay and address.
- Comeet careers pages, read from the positions data each company's hosted
  page carries (`comeet`).
- Ping An careers scraper: the openings of the whole group on the social
  hiring page of `talent.pingan.com`, with their text, city and last
  change. Openings of Ping An Bank, Lufax and OneConnect carry those names.
  The list keeps openings nobody closed (2018 intern programmes among them):
  those unchanged for a year are left out unless `max_age_days` says otherwise.
- Shopify careers scraper: every role listed on `shopify.com/careers`, with
  each place as an entry (country of "Remote - Ireland" and the like), and the
  text, posting date and employment type from each role's page. A role whose
  page is gone (410) is left out.
- Bending Spoons careers scraper: every position of `jobs.bendingspoons.com`
  from one page, with its offices and remote countries as places, contract,
  schedule, the stated annual pay range and the text of its sections. The site
  gives no posting date.
- `SmartRecruitersScraper(changed_since=...)` reads the listing's pages in
  order while each lists a posting released at that time or later, and
  returns only those postings and undated ones. It relies on the listing
  coming newest first by `releasedDate` (20 of 20 sampled companies,
  December 2026). A posting closed since that time is not reported: only a
  whole read shows it gone.
- `WorkdayScraper(changed_since=...)` reads a board's pages in order while
  each lists a posting from the day before that time or later, and returns
  the postings they list. Boards list their newest postings first, a few in
  groups that each start again from the newest; 20 of 24 sampled boards
  were strictly in order (December 2026). A board whose recent postings
  reach the 2,000-result cap of a search is read as without `changed_since`.
  A posting closed since that time is not reported: only a whole read shows
  it gone.
- `EuresScraper(changed_since=...)` lists only the vacancies modified at or
  after that time: the portal sorts by modification time, so each slice is
  read page after page until an older vacancy, and split by place when it
  holds more changes than it reads quickly. Five hours of changes took 261
  to 560 requests (9,405 to 21,114 vacancies, December 2026).
  `changes_complete` is False after a read that could not reach every change.
- `BundesagenturScraper(changed_since=...)` lists only the postings published
  since that time's day in Germany, through the API's `veroeffentlichtseit`
  filter (0 for today). The day's postings took 17 requests (December 2026).
- `BaseScraper.get_details(job)` returns an enriched copy of a job, read from
  the source's page or API for that one posting, to tell whether a posting
  that left its listing is closed. Native implementations send as few
  requests as the source allows, without retry. A failed read raises
  `DetailFetchError` with the answer's `status_code`, `url`, the start of its
  `body` and the source's `error_code`; an implementation that reads closure
  from the answer itself raises `PostingClosedError`. An answer that does not
  name the posting (its title, and its id on EURES, Phenom and Oracle) is a
  `DetailFetchError`, never a live posting. The default adapts the
  provider's `get_description` and cannot report failures that method
  swallows. How each native source signals a closed posting:
  - Workday: `DetailFetchError` with status 404, or 403 with error code `S22`.
  - EURES: `DetailFetchError` with status 404 and error code
    `se.jv.error.notAvailable`.
  - Phenom: `DetailFetchError` with status 410; a served posting whose status
    is closed, expired or filled raises `PostingClosedError`.
  - Oracle: an empty result for the requisition raises `PostingClosedError`.
  - SuccessFactors: a job page whose "position filled" notice stands in for
    the posting, or a legacy page's "no longer available" message, raises
    `PostingClosedError`.
- onapply career sites, including those whose page forwards to the
  employer's own website (`onapply`).
- ReachMee career sites, read by the field id of each column a customer
  shows (`reachmee`).
- coveto career portals (`coveto`).
- Homerun career sites, read from their public job feed (`homerun`).
- Bizneo career sites, on `bizneo.cloud` and on employers' own domains (`bizneo`).
- Jobtoolz career sites, on employers' own domains and on `jobtoolz.com`
  (`jobtoolz`).
- BITE career sites, on employers' own hosts (`bite`).
- Paradox career sites, on employers' own hosts (`paradox`). Postings Paradox
  copies from the employer's other ATS are left out.
- Schema.org posting data with raw line breaks inside its strings is read.
- Employers' own career sites whose sitemaps list job pages carrying
  schema.org JobPosting data (`career_site`). robots.txt is read for each
  host, and a posting past its `validThrough` day is left out.
- onlyfy career pages (`onlyfy`).
- Pandapé career pages (`pandape`).
- CareerPlug hiring sites (`careerplug`).
- HiringThing job boards, on its own and on partner domains (`hiringthing`).
- isolved Hire career portals (`isolved_hire`).
- `Job.uuid`: the UUIDv7 the hosted dataset gives a posting the first time it
  publishes it, kept while the posting keeps its `global_id`.
- Native `get_details` for Greenhouse, Lever, Ashby and SmartRecruiters. How
  each signals a closed posting:
  - Greenhouse, Ashby: 404, as a `DetailFetchError` with that status. A board
    deleted or renamed answers the same 404, so the status alone does not tell
    a closed posting from a gone board.
  - Lever: 404, as a `DetailFetchError` with that status, with the same caveat;
    a board whose own page is gone raises `PostingClosedError`.
  - SmartRecruiters: an answer naming the posting with `"active": false`
    raises `PostingClosedError`.
- Bundesagentur: native `get_details` reads one posting's detail in one
  request, from its reference number or job search URL. A posting taken down
  answers 404 with the code `STELLENANGEBOT_NICHT_GEFUNDEN`, as a
  `DetailFetchError` with that `error_code`; an answer that does not name the
  posting is a failure.
- MyCareersFuture: native `get_details` reads one posting from
  `/v2/jobs/{uuid}` in one request. The endpoint still answers for a closed
  posting: status `Closed` raises `PostingClosedError`; `Open` and `Re-open`
  are live.
- `Job.company_website`: the employer's own website as its board links it.
  JOIN (`company.url`), JazzHR (the listing's JSON-LD), Eightfold (the domain
  the board answers for) and Ashby (`organization.publicWebsite`) set it on
  every job of a board. With descriptions on, Breezy (the header's website
  button) and iCIMS (`hiringOrganization.sameAs`) set it on each job whose
  page was read. A link to an ATS, a job board, a social profile or a link
  shortener is dropped. No extra request: Ashby's check that its hosted pages
  are open becomes a GET of the board page (5 to 6 kB compressed) instead of
  a HEAD.
- Eightfold: `source_created_at`, from the listing's `creationTs` or `t_create`.

### Changed

- CareerPlug: `CareerPlugScraper(slug, include_descriptions=False).fetch()` reads
  a site with a single job from its home page, not from the posting page its list
  redirects to, which the site allows 150 times per five minutes. Such a job then
  comes without its text.
- Personio, Recruitee, BambooHR and Comeet: `raw` keeps the experience level the
  source states for a job (`seniority`, `experience_code`, `minimumExperience`,
  `experience_level`), in the source's own words. Personio's comes from the
  feed's codes, with `yearsOfExperience`, or else from the listing's label.
- Frontline AppliTrack, SuccessFactors and UKG: detail reads (`get_details`)
  without a proxy share their connections, so a page no longer waits for a new
  one. A connection that a site refuses is not used again.
- TalentBrew: a code that an employer puts in place of the city no longer counts
  as the place, which comes from the page's own label.
- Every client takes the CA bundle its thread already loaded, also one made for
  a single request. Loading it took 40 to 70 ms of CPU for each posting read.
- Apple reads its list eight pages at a time and returns one job per position,
  with all its places and their country. A posting is read from its JSON: its
  text gains the responsibilities and the pay section, and the job its pay
  range. Evergreen roles no longer carry the time of the read as their date.
- Greenhouse, Manatal and SmartRecruiters: the pay the source states in its JSON
  fills the salary fields. Greenhouse's pay ranges are also kept one by one in
  `compensation_components`, on-target earnings and rates per visit apart from
  the base salary. Manatal's only where the employer shows it.
- Descriptions keep the page's paragraphs, lists and headings, which came back
  as one line, for ADP, BambooHR, Crelate, Darwinbox, Get on
  Board, JazzHR, JOIN, Oracle, Paycor, Phenom, Recruitee, Sólides,
  SuccessFactors, Taleo, Teamtailor, Traffit and We Work Remotely: a blank
  line between paragraphs, `* ` before an item, `#` before a heading, `**`
  around a line all in bold. The words are the same. Two empty lines stand
  between the texts that Oracle, Recruitee and Traffit give apart.
- JazzHR: an ad whose page has no JobPosting block, as most older than 90 days,
  keeps its paragraphs, lists and headings too; its text broke at every tag.
- Cornerstone: `get_details` reads the posting's own answer, whose text has
  its paragraphs, lists and headings; the listing's has none. One request per
  job; `get_description` does it for a job without a text. `fetch` is unchanged.
  Tenants that refuse that read without their career site's cookies (Henkel,
  World Bank) are read with them.
- Career sites leave out open applications ("Initiativbewerbung", "Open
  application", "Expression of Interest"), which offer no job. The title
  check is shared, built from the phrases the platform readers leave out.
- Dayforce: every board is read from its career site's search on
  `jobs.dayforcehcm.com`, in each language the site offers, and no longer from
  the job feed API on `www.dayforcehcm.com`, whose robots.txt disallows every
  path. The site gives no job family, job function, education or employment
  indicator: `department`, `team`, `job_category`, `education_requirements`,
  `employment_type` and `commitment` stay empty, and `location` names the
  city, state and country without the street. `company` falls back to the
  name the site gives, and `apply_url` is the posting's apply page. The
  search gives a posting's text without the header and footer of its page, so
  a listed job carries no description: `get_description` reads it from the
  posting's JSON, a twentieth of its page's size, or from the page for
  anything but a posting the site shows.
- Published files: `is_stale` marks a job not on its board at its source's
  latest read (kept from an earlier read while the board failed), no longer
  a posting dated over a year before the snapshot. A job still listed is not
  stale however old its posting; filter on `posted_at` for that.
- AppliTrack: a posting whose text is only in attached files gets the text of
  those PDFs (read with pypdf, now in the `scrapers` extra), after the short
  text the listing shows for it. Scans, documents besides the posting's own
  (salary schedules, handbooks, benefit guides) and text that reads as no
  prose give none. When some files are named as the job description or
  posting, only those are read. A posting that shows its text without a
  "Show/Hide" toggle gets that text. `include_descriptions=False` keeps the
  listing's texts and reads no attachment; `get_description` reads one
  posting's attachments.
- jobs.cz: `get_description` reads a posting that moves to its employer's
  career site (`<name>.jobs.cz`) there. Most of these sites render the
  posting on the server; the others are rendered in cloakbrowser, when
  installed, with one browser kept for the scraper until `close()`. Only the
  body of the one posting the page shows is taken: a page in another layout,
  or of another posting, gives no text. The sites refuse an address that
  sends them about 100 requests in a few minutes, so each scraper sends
  them one request every 5 s, and a refused or failed read raises. `fetch()`
  leaves these pages out and keeps their address in `raw["career_site"]`.
- Places follow one rule across scrapers. `location` names every place a
  posting lists: Lever, Ashby, Breezy, OnApply and the Workable marketplace
  gave only the primary place, and now add the others after it (Wellfound
  joins with `; ` instead of `, `). A rollup such as "Mehrere Standorte"
  gives way to the places. With one place the text is unchanged.
- A job's `country_iso` is its primary place's country whenever the scraper
  lists places with countries, so a posting in several countries no longer
  leaves it empty. Country codes are upper-cased, `UK` becomes `GB`, `EL`
  becomes `GR`, and any other value that is not two letters is dropped.
- docs/JOB_SCHEMA.md says how `location`, `locations` and `country_iso`
  relate.
- `global_id` carries the board for the providers whose job ids repeat
  across employers (Avature, BambooHR, Beisen, Cornerstone, Eightfold, iCIMS,
  Jobvite, Personio, Phenom, SuccessFactors, Taleo):
  `icims:careers-acme.icims.com:6983` instead of `icims:6983`. In the
  2026-11-18 snapshot, 210,355 rows shared their `global_id` with a posting of
  another employer; 77 remain, each the same requisition listed twice by one
  employer. `Client.load()` builds the same ids for files without the column.
  Ids of the other providers are unchanged.
- Teamtailor: a career site served on the employer's own domain is read by
  passing its address as the slug.
- Zoho Recruit: a career site served on the employer's own domain is read
  by passing its address as the slug (`https://careers.example.com/jobs/Careers`);
  its jobs' pages are read on that host.
- `Fetcher`: the clients a thread creates share one SSL context, so the CA
  bundle is loaded once per thread instead of once per client (about 30 ms of
  CPU each). A SmartRecruiters detail read, one client each, drops from 70 to
  22 ms of CPU.
- `Fetcher` takes `connect_timeout`, a shorter limit for opening a
  connection than for the answer. A network failure that exhausts the
  retries names its type: `failed after 3 attempts: ConnectTimeout`.
- AppliTrack: a connection gets 15 s to open, or `timeout` when that is
  shorter; the answer keeps `timeout`.
  The new `max_fetch_seconds` bounds the whole listing read, retries
  included. It is off by default, so a caller must pass it.
  On 2026-12-08 www.applitrack.com dropped every connection, and each board
  took 3 x 120 s to fail. On 2026-12-07 one board's listing took 3,602 s.

### Fixed

- Eightfold: `fetch()` reads the descriptions of a board with ten jobs or fewer.
  It stopped after the one listing page, before the postings were read.
- NEOGOV: asked for several agencies at once, the site can answer one with the
  feed of another. Such a feed is now an error, no longer read as the agency's.
- ApplicantStack: some boards' job pages carry no schema.org data. Their jobs now
  come with the description the page shows (602 of 8,299 jobs had none).
- Dayforce: a posting in a language named with its script (`zh-Hans`) links to
  its page; under `en-US` that page answers 404.
- SmartRecruiters: a posting renewed while a board's pages are read goes back
  to the first page and was missed. That page is now read again after the last
  one, and a posting listed on two pages is returned once. Domino's renews
  about twenty a minute: 25,177 postings read of 25,177, January 2027.
  `listing_whole` says whether a read found as many postings as the listing
  states.
- Dayforce descriptions are no longer empty or cut when a page holds images
  given as data or a style on every word: both are removed before the limit of
  25,000 characters applies.
- A Dayforce site its tenant turned off, whose job and apply pages no longer
  open, lists no job.
- Factorial portals on `factorial.es` and `factorialhr.com.br` are read, and a
  sitemap on any other host fails instead of giving an empty board. A posting's
  facts are told apart by their icon: pay is no longer read as a place, the
  place in "Hybrid (place)" is kept, and permanent part-time jobs are part-time.
- Paycom portals served by `phx.us-west.paycomonline.net` are resolved and read;
  their slug is the portal URL.
- Sitemap readers accept a sitemap signed in a comment after its last tag, as
  WordPress plugins write it.
- Sitemap readers pick up a pay range given on `baseSalary` when its nested
  `value` gives only the pay period.
- EURES can now read more than 10,000 changed vacancies in a single region.
  It checks the coverage of narrower queries, varies the page size for
  large batches with one timestamp and retries a failed page after a pause.
  If a batch moves during these checks, the scraper rereads just that
  part of the search before reporting an incomplete update.

- UKG Pro Recruiting boards on a tenant's own `{tenant}.rec.pro.ukg.net` host are
  resolved and read.
- ReachMee: a Norwegian open application (`Åpen søknad`) is left out, as a
  Swedish one is.
- Career sites and Paradox: a site's robots.txt `Crawl-delay` spaces every
  later request to its host, each try included, on top of the pacer given,
  whose other hosts keep its pace. `HostPacer.space` keeps a host's
  requests that far apart for the rest of the run.
- Career sites and Paradox: a posting page answered with anything but
  the page (a bot challenge's 202) fails the read; the posting was left out
  and so reported closed.
- Phenom: `get_details` raises `PostingClosedError` for a removed posting,
  whose page answers 410 with no job in its data (`hits: 0`), when that page
  is the link its listing row gave itself, now kept as `raw["jobUrl"]`. A
  link built from the scraper's site path stays a `DetailFetchError`: a live
  posting not published under that path answers the same. The body a
  `DetailFetchError` keeps (2,048 characters) ends before that data on real
  pages (about 31,000 characters in).
- jobs.cz: a listing page past a city's last one ends that city's walk. Its
  redirect is no longer followed: the session cookies it sets replaced the
  cookie that asks for the classic listing, and the read failed when the
  site then sent it to the beta site.
- AppliTrack: the script the listing writes once between two of its
  document.write calls no longer ends up in the posting it lands in (225
  descriptions in December 2026 carried `function setUpPageBreaks()`).
- Mercor: a listing refused to httpx (403 or 406) is read again through httpcloak.
  The API's load balancer refuses httpx since December 2026.
- Pandapé: a list page refused (403) is asked for again after 30 s, then
  60 s, as vacancy pages already were. The site refuses an address that
  reads fast for a minute or two; a company read through it failed at once.
- Built In: a job that can be remote no longer lists Fully, Valais (CH), where
  Built In places an office written "Fully remote" (17 jobs, December 2026).
- TikTok: a list that ends before its count (an empty or short page, or a
  refused page after the first) is read again once, then fails the run instead
  of returning part of the list. A refused first page fails at once. ByteDance
  reads its list again on such a page too.
- iCIMS: a board the catalog names only by its host label (`retail-shaneco`)
  takes the employer name from the posting page.
- TalentBrew: job links are read on sites whose paths are not in English.
- CareerPlug, jobs.ch, Y Combinator: when the page of one job fails, the reads
  still under way for the others stop with it.
- SuccessFactors `get_details` reads the place and country from a legacy
  requisition row even when the brand comes first. When `get_description`
  reads a job page, it fills in any location, country or posting date
  missing from the listing.
- SuccessFactors: a site on the employer's own domain whose certificate has
  lapsed is read from SAP's name for it (`*.jobs2web.com`), whose certificate
  is checked. A site that refuses plain httpx (403/406) is read through
  httpcloak.
- Eightfold: a board that refuses both job listings and has no careers page
  any more is reported as not found.
- `Fetcher`: escalating to httpcloak leaves the `User-Agent` to httpcloak,
  keeps `follow_redirects=False`, and returns each header as one string.
- WinTalent: requests send a full browser `User-Agent`. The WAF in front of
  `wecruit.hotjob.cn`, which hosts most portals, answers 405 to a bare
  `Mozilla/5.0`.
- Workday: a search answered with HTTP 500 is sent again, like a 502, 503 or
  504, instead of ending the board.
- Workday: when a capped search's split misses jobs, a value narrowed down
  below the cap is sized by its own search, not by its count in the wider
  one. Accenture's board counts each city about 2% above what a search for it
  returns, and the difference was read as missed jobs: cities and skills were
  paged whole, and the board took 8,923 requests instead of 5,733. The board
  now gives 8 fewer of its 36,448 jobs: only those extra reads reached them,
  through splits the scraper already reports as uncountable.

## [0.4.0] — 2026-11-19

### Added

- Structured fields on `Job`, set only when the source states them:
  `locations` (each advertised place of work, with city, region, country and
  whether it is the primary one), `workplace_type`, `compensation_components`
  (base salary, bonus, commission, equity or allowance, with unit, bounds,
  period and tier), `workload_percentages`, `job_category`, `engagement_type`,
  `education_requirements` and `skill_requirements` (with the priority the
  source gives them), and `source_created_at` / `source_updated_at`.
  `Client.load()` returns these columns, as nulls when a file does not carry
  them.
- Greeting career sites.
- Feishu Hire career sites.
- Zoho Recruit career sites.
- MyCareersFuture, the public job portal of Singapore.
- Manatal career pages.
- Jobberman (Nigeria, Ghana), BrighterMonday (Kenya, Uganda) and Emploitic
  (Algeria) job boards.
- Varbi employer RSS scraper with complete descriptions, public detail metadata,
  locale-independent tenant IDs, URL resolution, and a validated employer catalog.
  Malformed feeds fail closed. With detail enrichment enabled, removed or expired
  detail pages are excluded and mismatched pages or unrecognized deadlines fail
  closed. Date-only application deadlines are preserved in `Job.raw`.
- JD.com careers scraper: the openings of the whole group from the public
  list of `zhaopin.jd.com`, with their text, business unit, place and
  requisition number. The site has no page per opening, so each job links to
  the list page.
- Workable XML feed (`WorkableFeedScraper`): every job published on Jobs by
  Workable from the one file Workable offers for bulk use, one job per
  shortcode with all its locations and its URL unchanged. Workable shares the
  feed address on request (`feed_url` or `ATS_SCRAPERS_WORKABLE_FEED_URL`) and
  asks for at most one download per hour.
- `transport`: Workday and the scrapers that read through the shared `Fetcher`
  take an `httpx.AsyncBaseTransport` that sends their requests instead of a
  direct connection or a proxy, for example one that forwards them to another
  service. Pass it to the constructor, or set the `transport` attribute where
  the constructor does not list it. It is never closed by the scraper. Workday's
  `get_description` needs it to be an `httpx.BaseTransport` as well.
- `HostPacer`: starts requests to each host at most a given number of times per
  second, shared by every scraper it is given to, across threads and event
  loops. `key` paces groups of hosts together. Workday takes it as `pacer`.
- Bundesagentur: `proxies` takes routes in order of preference, `None` for a
  direct connection. A route that meets a 403, a 429 or a network error rests
  for five minutes while the next one carries the requests. A single `proxy`
  is used as well.
- `CloudBrowser`: a browser passed to a scraper as `cloud_browser` for pages
  plain HTTP cannot load. Avature reads boards that refuse httpx and httpcloak
  through it. `ats_scrapers.cloud_browser` rents one from Browserbase, Browser
  Use, Kernel or Notte with your own API key (`cloud-browser` extra), keeps one
  session for every page and stops it on `close()`, `aclose()` or the end of a
  `with` block. Other browsers fit by subclassing `CloudBrowser`.

### Changed

- Descriptions keep the text the employer supplied. Job Bank Canada, Workable,
  Y Combinator, Meta and jobs.ch read the full posting when the listing has no
  body, Wanted and MANFRED add the sections they left out, and Workable drops
  the widget header and Apply footer.
- EURES no longer builds a description from skills, application instructions
  or employer text, and jobs.ch and Programathor no longer use the page's SEO
  summary: a posting without a body has no description.
- The hosted dataset moves to `https://storage.stapply.ai/jobs/v1/`, the new
  default manifest URL. `jobhive/v1` keeps working as a mirror.
- Dataset downloads (`search`, `Client`, `Manifest.fetch`) identify themselves
  as `ats-scrapers/<version>` in the `User-Agent` header. A client you pass in
  keeps its own headers.
- Workday: `get_description` keeps its connection to the site open between
  jobs. `close()` releases it.
- Paylocity reads the job pages of a board eight at a time instead of two.
- Avature uses Browserbase only through `cloud_browser=BrowserbaseBrowser()`. It
  no longer reads `BROWSERBASE_API_KEY` and `BROWSERBASE_PROJECT_ID` by itself,
  and `ATS_SCRAPERS_DISABLE_BROWSERBASE` is gone: without a `cloud_browser`, a
  refused board raises.

### Removed

- The dataset pipeline (`scripts/`, `pipeline/`) and the snapshot archive
  workflow. The library and the company lists are unchanged.

### Fixed

- Avature: a board behind an AWS WAF JavaScript challenge is read in the
  `cloud_browser` when one is given, instead of raising. Without one it raises
  as before.
- Cloud browsers read a page behind an AWS WAF challenge once the challenge has
  reloaded the real page, and read again a page that is still navigating.
- jobs.ch: a 403 that follows answered requests pauses every search request
  (30 seconds, growing to 300) and resumes at a slower pace, instead of skipping
  the refused date windows and pages. A block that outlasts every pause fails
  the fetch instead of returning part of the board.
- jobs.ch: a posting's detail that its route refuses (403) or cannot reach is
  read through the other route, the scraper's own address or `PROXY`, and the
  next detail starts on the route that last answered.
- Paycom: a listing that changes while it is read, a job posted or closed
  between two pages, is read again from the start, up to 3 reads, instead of
  failing the count check.
- WinTalent: a recruit type whose pages disagree, page 1 being served from a
  stale cache, is read again from page 1 after 330 seconds, up to 3 reads,
  instead of failing.
- Programathor: badge text nested in a job card's title is removed from the
  title.
- Fetcher: the timeout given to httpcloak is passed in seconds, the unit
  httpcloak expects, instead of being multiplied by 1000.
- Avature: a board refused with 406 to both httpx and httpcloak raises instead
  of returning no jobs. The `proxy` argument is now used for listing and job
  pages.
- Avature: job links to `FolderDetail` pages (Epic, KPMG Ireland, Rosewood,
  Smurfit Westrock) and to Maximus's `Job-Description` pages are read, and
  `folderOffset` pages are followed. Share links (`mailto:`) are no longer read
  as a job.
- Avature: a first listing page without a job link raises when it states a
  result count above zero, and a board that redirects to a site that is not
  Avature is reported as not found.
- Tesla: the browser goes through the `proxy` argument when one is given, and
  through the `PROXY` environment variable only otherwise.
- Eightfold: a listing page that answers 405, which Eightfold returns on every
  tenant for a few minutes once an address has sent too many requests, is retried
  after 30, 90 and 180 seconds instead of failing the board at once. A board
  still refused after that raises a `blocked (405)` error.
- Workday: listing and description requests go through `httpcloak` when it is
  installed. Workday's bot protection answers many plain Python clients with an
  HTTP 429 challenge from the first request, whatever the request rate. Without
  `httpcloak`, requests go through httpx as before and a warning says so.
- Workday: when one request of a board fails, the board's other searches and
  description requests are cancelled before its connection closes. They no
  longer run on after the error and fail with "the client has been closed".
- Workday: a bot challenge (HTTP 429 or 403 marked `cf-mitigated: challenge`)
  ends the board at once instead of being retried, since a retry gets the same
  challenge. Other 403 and 429 answers wait the `Retry-After` the server gives
  (seconds or a date) and end the board when it is longer than 30 seconds;
  without one they wait about 5 then 10 seconds, with jitter. A retry no longer
  holds one of the board's request slots while it waits, no wait follows the
  last attempt, and no wait runs past `max_fetch_seconds`. The error still names
  the last HTTP status. Descriptions stop being requested after one is refused
  with 429 or a challenge, and a warning says so.
- Bundesagentur: a request refused with 403 or 429, a server error or a network
  error is retried with backoff capped at two minutes, up to 14 attempts (about
  16 minutes), while other pages go on, so one refused page no longer ends a full
  scrape. The scrape still fails when a page stays refused that long or a run
  meets 5,000 such failures. `transient_failures` counts them by type.
- Bundesagentur: a slice that shrinks while it is read stops at its new end. A
  page past the end of the results counts as the last page instead of an invalid
  response that failed the whole scrape.
- Phenom: a board with more than 9,900 jobs is split by category and state, so every
  job is collected instead of the first 9,900.
- Oracle: a site with more than 10,000 jobs is read in two parts by posting date, so
  every job is collected instead of the first 10,000.
- Avature: listing pages follow the portal's own pagination links, so a portal that
  serves fewer jobs per page than asked, pages by `projectOffset`, or redirects to
  another host is read to the end instead of stopping after the first page.
- Avature: job links of the form `JobDetail?jobId=N` are read, so portals such as
  Booz Allen no longer return no jobs.
- iCIMS: a board is read past 200 pages (up to 2,000), and a board past that raises
  instead of returning the first 4,000 jobs.
- Zoho Recruit: a career site that lists 750 jobs, the most one page carries, is
  logged as a warning, since the site may have more.
- Beisen legacy: a tenant that moved to the current Beisen portal raises instead of
  returning no jobs, and a closed tenant is reported as not found. Anmei Group is
  listed under `beisen`.
- Moka: a board is read up to 50,000 jobs instead of 10,000, and a board past that
  raises instead of returning a cut list.
- Workday: a board above the 2,000-job search cap is also split by the country and
  city facets Workday nests under `locationMainGroup`, and no longer by the
  `distance` facet, which never splits it. A facet that leaves jobs without a value
  is used only when no other one covers them all, and a search that still cannot be
  split below the cap is logged.
- TalentBrew: a site above 10,000 postings is read newest first and then oldest
  first, so up to 20,000 postings are collected instead of the first 10,000.
- Amazon: the search total stops at 10,000, so the board is read per business category
  and every job is collected.
- Arbetsförmedlingen: one search returns at most 2,100 ads, so the board is split by
  publication date until each part fits, and a refused page raises instead of ending
  the walk.
- jobs.ch: one search returns at most 2,000 postings, so the board is split by
  publication date until each part fits. `query_seeds` now defaults to none.
- Y Combinator: the hiring filter stops at 1,000 companies, so the full company list
  is walked and the hiring companies kept.
- The Hub: every market is listed; the unfiltered list holds only remote jobs.
- jobs.cz: asks for the classic listing, since the beta site some visitors are sent to
  has no listings in its HTML and returned no jobs.
- Built In: waits out Cloudflare's short rate-limit challenge instead of ending the
  walk, and reads up to the listing's last page (1,000) instead of 200.
- EURES: slices above the 10,000-result cap no longer lose vacancies. Queries are
  split by every filter the portal accepts (location, contract type, experience,
  education, EURES flag, sector, schedule, languages, benefits, then ISCO
  occupations), each split is checked against its parent total, and vacancies left
  out are logged as warnings. Vacancies skipped because the portal reorders results
  with the same timestamp between pages are read again.
- EURES: reads the schedule list of each vacancy, so a vacancy without a contract type
  still gets a full-time or part-time employment type.
- Recruitee: a board whose careers site is closed, whose public API is disabled, or
  whose custom domain now sends readers to another job site is reported as not found.
- Wanted: requests are no longer rejected with 403 by the site's firewall, and
  description requests are paced under its rate limit.
- Wellfound: reads the job data embedded in every page of each role, descriptions
  included, without Firecrawl. Listings imported from an ATS are skipped unless
  `include_ats_imports=True`. `firecrawl_api_key` stays available; the
  `FIRECRAWL_API_KEY` variable alone no longer enables it.
- Bundesagentur: a search slice above the API's 10,000-result cap with no
  exact facet split is collected by German state and country, and the
  official sort orders fill in postings located only as "Deutschland". Full
  scrapes no longer stop on such a slice.
- Job Bank Canada: full scrapes read every result page the announced count
  implies, then read them again while postings are missing. The site's
  search replicas order postings of the same date differently from one
  request to the next, so a single walk repeated some postings and skipped
  others, and stopped partway.
- Meta, Tesla: `cloakbrowser` is pinned to 0.6.5, the last release that
  launches without a license key, with `playwright<1.65`.
- Meta: reads the renamed `job_search_with_featured_jobs_v2` field.
- Pipeline: a few failed boards no longer hold back ADP, Jobvite, Keka, PageUp, Paycom or Varbi.
- Lever, Gem, Recruitee: a board whose public page is closed is reported as not found.
- Avature: a tenant whose host no longer resolves is reported as not found, and
  a tenant behind an AWS WAF JavaScript challenge says so in its error. The
  Avature company row points at its own portal (`careers.avature.net/en_US/main`).
- PageUp: a tenant that moved to PageUp's newer career site is read from its
  RSS feed, with complete descriptions, instead of failing.
- Jobvite: a board that redirects away from Jobvite is reported as not found, a
  board that shows "No results found." is empty, job pages that the employer
  redirects to its own site are read on Jobvite, and a job that the unstable
  list order hides at a page boundary is fetched again. The catalogue drops
  Jobvite's demo tenant `piedpiper`.
- Keka: a tenant that no longer exists or has switched its careers portal off
  is reported as not found.
- HRMOS: a board that says it has no published jobs is empty instead of failing.
- Phenom: job links open the posting.
- Oracle: job links open the posting.
- Amazon: job links open the posting.
- Beisen: job links open the posting.
- Cornerstone: job links open the posting.
- Moka: job links open the posting. The scraper built
  `{tenant}/job/{id}`, which answers 404 on Moka's career sites; the posting
  lives at `{tenant}#/job/{id}`. Every Moka job published so far carried the
  dead form (32,610 rows in the 12 Nov 2026 snapshot).
- Ashby: jobs of employers whose hosted pages are closed no longer carry a
  link that shows "not found". 23 employers (Saronic, Form Energy, Cursor,
  Lemonade, Supercell, PostHog) list their openings on their own site; the
  API's `jobUrl` answered 404 for their 897 jobs on 14 Nov 2026. The scraper
  checks the hosted page with one HEAD request and, when it is closed, links
  each job to the embed view of its posting, which opens that posting, and
  records the employer's careers page in `raw["careers_page"]`. With the API
  off the scraper now reads the embed view, which also answers when the
  hosted pages are closed.
- Ashby: when the public API answers 404, the scraper reads the hosted board
  page (`jobs.ashbyhq.com/{slug}`) and each posting's page instead of reporting
  the employer as gone. Eleven employers with 298 openings on 14 Nov 2026 have
  the API off and the page public (Whatnot, EvenUp, Lime, Chainlink Labs). A
  board that answers 404 on both is still reported as not found. The catalogue
  gains those eleven and four more boards the API serves (monday.com, plancraft,
  Marathon Fusion, source.dev): 439 openings in all.
- Cross-source dedup, title passes (`pipeline/crossdedup.py`). A kept row now
  absorbs at most one row per other source and per place it lists, and the
  better source keeps all of its rows: one title advertised for 200 shops stays
  200 postings instead of one. Rows without a country are compared too (their
  place is judged on the city), employer names in non-Latin scripts get a key,
  and titles are compared without case, accents, punctuation, gender tags or a
  closing bracket. The fuzzy pass no longer treats a title contained in a
  longer one as the same job.
- `country_iso` derived from the location: a trailing `, CA` is California
  unless a Canadian province or city precedes it, and `Wilmington, DE` is
  Delaware. Both were published as Canada and Germany.
- Eightfold detail enrichment retries 429 responses using `Retry-After` or
  exponential backoff, and retries 5xx responses with linear delays. It stops
  the per-job detail calls for the rest of the run after a 403 or 405 block,
  or after a 429 that asks to wait more than a minute.
- Paycom: a retired portal ("Job board does not exist") is reported as not found.
- SuccessFactors: a site is reported as not found when it is deactivated, when
  its feed redirects away from a feed (to the employer's homepage or another
  ATS), when its host now serves Workday, does not resolve or presents a
  certificate for another name, and when a legacy career site does not know
  the company.
- SuccessFactors: legacy XML feeds of large employers, which take close to a
  minute to start, no longer time out.
- Catalogue: AkzoNobel, Bechtel and Viega move from SuccessFactors to Phenom,
  Gateway Foundation's site is now Alpharus Health's, MANN+HUMMEL's row points
  at `careers.mann-hummel.com`, and a duplicate Suntory Global Spirits row is
  removed.
- Cornerstone: a career site whose `{slug}.csod.com` host no longer resolves is
  reported as not found.
- Softgarden: a site whose domain belongs to no client, or to a removed
  company, is reported as not found.
- Phenom: requests name the client (`Mozilla/5.0 (compatible; ats-scrapers/1.0)`)
  instead of a bare `Mozilla/5.0`, which Akamai held until timeout on
  Electrolux's site. A site whose search page redirects to a page that is not
  Phenom's (KBR, SEI, Morningstar), or whose host no longer resolves, is
  reported as not found. The catalogue gains Trinzic.
- Workday: a tenant that Workday reports as moved to another data center
  (410 `ERR_TENANT_MIGRATED`), or that its host no longer serves (422
  `HTTP_422` on the first search), is reported as not found. A search that
  gives up after its retries names the last status or network error instead
  of `None`. Catalogue: Advocate Health, Alight, CliftonLarsonAllen, Carnegie
  Mellon (two sites), Comcast, Kohl's, Lilly (two sites), Lithia & Driveway,
  OneDigital, Petco, Saab and USIC point at their current data center, and a
  duplicate Stanford Health Care row is removed.
- Personio: a board that answers 403, 429 or anything but a JSON job list on
  one of its paths raises an error instead of being reported as not found or
  empty, a careers site that answers 404 on every path is reported as not
  found instead of empty, and a board with no openings is empty.
- join.com: a company that join.com deleted (410 "Resource deleted") is
  reported as not found.
- Fetcher: `missing_host_not_found` also covers a host whose CDN can no
  longer resolve the origin (Akamai's 503 "DNS failure" page on the last
  attempt).
- Oracle: a retired pod, whose host no longer resolves or whose CDN answers
  "DNS failure", is reported as not found.
- iCIMS: a portal that asks for a password, closed to the public, is reported
  as not found.
- Darwinbox: a tenant that Darwinbox does not host ("Invalid subdomain") is
  reported as not found.
- Beisen: a portal switched off with the notice 企业已暂停招聘 ("recruiting
  paused") is reported as not found; another notice is quoted in the error.
- Eightfold: a host whose company group no longer exists ("Group ID not
  found") is reported as not found.
- Paycom: a page that comes back one row short, followed by a page that
  repeats a row, no longer fails the count check; jobs are counted once.
- Catalogue: Sapiens leaves SuccessFactors; `careers.sapiens.com` now
  redirects to HiBob.

## [0.3.0] — 2026-09-02

### Added

- 19 installable source adapters: ADP Workforce Now, Beisen, Beisen Legacy,
  ByteDance, Darwinbox, Dayforce, Gupy, HERP, HRMOS, Job Bank Canada, Jobvite,
  Keka, Moka, PageUp, Paycom, Paylocity, SEEK, Softgarden, and UKG Pro.
- Careers-URL resolution for the newly supported multi-tenant platforms.
- `Job.application_deadline` for explicit source-provided deadlines, currently
  populated from `g:expiration_date` in SuccessFactors RSS feeds.
- Workday posting start and end dates in `Job.raw` when supplied by the detail
  endpoint.

### Changed

- SuccessFactors supports legacy XML feeds in addition to the existing API.
- Bundesagentur uses the v6 API with expanded profession coverage, bounded
  retries, and fail-closed handling for incomplete responses.
- Dayforce supports multiple public-feed variants used by different tenants.
- Moka scraping installs AES-CBC support through the `scrapers` extra.
- The package description no longer embeds dataset counts that become stale
  between releases.

### Fixed

- ByteDance retries a full catalogue snapshot when upstream changes cause
  overlapping offset pages, while still failing closed on repeated mismatch.
- Workday retries transient HTML outage responses instead of treating them as
  successful JSON payloads.
- The shared fetcher distinguishes exhausted retryable failures and passes
  timeouts to `httpcloak` in the units it expects.
- Reliability and parsing fixes for BambooHR, iCIMS, Oracle, The Hub, Uber,
  Workable, and several newly added providers.

## [0.2.0] — 2026-07-23

### Added — company discovery without ATS knowledge

Nobody knows OpenAI runs on Ashby. Two new package-root entry points
remove the need to know the `(ats, slug)` pair:

- `get_scraper_for_url("https://jobs.ashbyhq.com/openai")` — builds
  the right scraper from a public careers URL. Recognizes 20+ ATS URL
  shapes (path-tenant, subdomain-tenant, and full-URL platforms like
  Workday/Taleo/iCIMS). `resolve_careers_url(url)` exposes the raw
  `(ats, slug)` mapping.
- `find_company("openai")` — case-insensitive name/slug lookup over
  the hosted companies directory (`Client.companies()`, cached
  in-process; exact matches rank first).

### Added — `ScraperRegistry.has_scraper(ats)`

Skip dataset sources this package can't scrape yet without catching
`ScraperError` (GH-185). The hosted dataset can list a source before a
matching scraper ships — `search()` already tolerates that; this makes
the scraper side symmetric.

### Fixed

- Search filters now treat user input as literal text instead of a regular
  expression, so values containing characters such as `+`, `(`, or `[` work
  correctly and cannot trigger regex errors (GH-182).
- Unknown hosted dataset sources remain usable even when the installed
  package does not yet define a matching enum member or scraper (GH-185).

### Security

- Multi-tenant scraper constructors now validate slugs before interpolating
  them into hostnames or URL paths, preventing malformed tenant input from
  escaping the intended ATS origin.

## [0.1.0] — 2026-07-22

Initial release of `ats-scrapers`:

- A Python client for querying the hosted job dataset (`search`,
  `Client`, `list_ats`, `Manifest`), including a compatibility backfill for
  `global_id` when reading legacy schema-v2 dataset artifacts.
- A shared `Job`/`Company` schema and 52 scraper adapters for ATS
  platforms and job sources.
- Async-first scrapers: every adapter implements `async def afetch()`;
  the sync `fetch()` wrapper is safe to call from inside a running
  event loop (Jupyter, FastAPI) — it runs the coroutine on a worker
  thread instead of crashing in `asyncio.run`.
- A shared HTTP layer, `ats_scrapers.fetch.Fetcher` (exported at the
  package root): retries/backoff with `Retry-After`, status→exception
  mapping, client lifecycle, default headers, proxy configuration
  (`ATS_SCRAPERS_PROXY`, legacy 4-colon `PROXY`), and two engines —
  plain httpx and httpcloak TLS impersonation — with per-scraper
  declared escalation for 403/406-blocking load balancers.
- `WorkdayScraper.from_url(...)` documents the full-careers-URL slug
  contract; `include_descriptions` and `proxy` are `BaseScraper`
  constructor parameters; `Job.fetched_at` is timezone-aware UTC.
- Optional extras: `[parquet]` (full-snapshot search), `[scrapers]`
  (BYO scraping), `[all]` (both).

The installable package is the library only — dataset publishing and
orchestration live in the repo-only `pipeline/` directory. The package
is installed as `ats-scrapers` and imported as `ats_scrapers`. It
replaces the retired `jobhive-py` distribution.
