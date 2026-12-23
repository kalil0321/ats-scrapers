# ats-companies

Tenant lists per ATS — every company that **ats-scrapers** scrapes lives in
one of the CSVs here. New rows here = new companies in the dataset.

One file per ATS, named `{ats}.csv`. The canonical schema is
`name,slug,url`:

```csv
name,slug,url
Acme Corp,acme,https://acme.greenhouse.io
```

- `name` — display name. Free-form. Used as `Job.company` until the
  scraper resolves a richer value from the live page.
- `slug` — the tenant's identifier on its ATS: stable, and unique within
  the file. Most scrapers take it as their input; Oracle, Workday,
  SuccessFactors, ADP, Phenom and a few others read the board's address
  in `url`, which carries a host the slug does not give.
- `url` — the canonical public careers URL. User-facing — safe to
  ship to consumers as a link.

`ats_scrapers.scraper_for(row, ats="oracle")` builds the right scraper from
a row, whichever column it needs, and passes the extra columns some files
carry (`locale` and `country` for Phenom, `domain` for Eightfold).

> **Schema migration in flight.** A few files still use the legacy
> two-column shape (`name,url`) where `url` is the bare slug. The
> publisher tolerates both: legacy files get an empty `slug` in the
> aggregated R2 output so the published schema (`ats,name,slug,url,options`)
> stays uniform.

## URL formats by ATS

| ATS | Example |
|---|---|
| applicantstack | `https://<slug>.applicantstack.com/x/openings` |
| ashby | `https://jobs.ashbyhq.com/<slug>` |
| avature | `https://<slug>.avature.net` |
| bamboohr | `https://<slug>.bamboohr.com/careers` |
| beisen | `https://<slug>.zhiye.com` |
| beisen_legacy | `https://<slug>.zhiye.com/Social` |
| bite | `https://<career host>` (the slug is this address) |
| bizneo | `<slug>/jobs`, where the slug is the site's address (`https://{host}`, on `bizneo.cloud` or the employer's domain) |
| brassring | `https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=<partner>&siteid=<site>`, where the slug is `{partner}/{site}` |
| breezy | `https://<slug>.breezy.hr` |
| careerplug | `https://<slug>.careerplug.com/jobs` |
| comeet | `https://www.comeet.com/jobs/<slug>`, where the slug is `{company}/{uid}` |
| compleo | `https://<slug>.compleo.com.br` |
| concludis | `https://<slug>.concludis.de` |
| cornerstone | `https://<slug>.csod.com` |
| coveto | `https://<slug>.coveto.de/public/jobs/` |
| crelate | `https://jobs.crelate.com/portal/<slug>` |
| darwinbox | `https://<slug>.darwinbox.{in,com}/ms/candidate/careers`, or `https://<tenant>.darwinbox.{in,com}/ms/candidatev2/<portal>/careers/allJobs` for a portal other than main, where the slug is `{tenant}/{portal}` |
| dvinci | `https://<slug>`, where the slug is the career site's host: `<tenant>.dvinci-hr.com`, `<tenant>.dvinci.de` or the employer's own |
| easycruit | `https://<slug>.easycruit.com` |
| eightfold | `https://<slug>.eightfold.ai/careers` |
| emply | `https://<slug>.career.emply.com` |
| eploy | `https://<slug>.eploy.net` |
| factorial | `https://<slug>.factorial.com` |
| gem | `https://jobs.gem.com/<slug>` |
| gr8people | `https://<site host>` (the slug is this address) |
| greenhouse | `https://job-boards.greenhouse.io/<slug>` |
| hiretrue | `https://hiretrue-prod.com/hiretrue/ce3/job-board/<slug>` (the slug is the board uuid) |
| gusto | `https://jobs.gusto.com/boards/<slug>` |
| hiringthing | `https://<board host>` (the slug is this address) |
| homerun | `https://<slug>.homerun.co` or the employer's own career site (the slug is the Homerun name) |
| icims | `https://careers-<slug>.icims.com` |
| jazzhr | `https://<slug>.applytojob.com` |
| jobscore | `https://careers.jobscore.com/careers/<slug>` |
| jobtoolz | `https://<site host>` (the slug is the host; for `<tenant>.jobtoolz.com` it is the tenant) |
| join_com | `https://join.com/companies/<slug>` |
| kallidus | `https://<slug>.kallidusrecruit.com` |
| lever | `https://jobs.lever.co/<slug>` |
| mercor | seed file only — Mercor exposes no per-company endpoint |
| moka | `https://app.mokahr.com/social-recruitment/<slug>/<site_id>` |
| neogov | `https://www.governmentjobs.com/careers/<slug>` |
| onapply | `https://<slug>.onapply.de` |
| onlyfy | `https://<slug>.onlyfy.jobs` |
| oracle | `https://<host>/hcmUI/CandidateExperience/...` |
| pandape | `https://<slug>.pandape.infojobs.com.br` |
| paradox | `https://<career host>` (the slug is this address) |
| paradox_olivia | `https://olivia.paradox.ai/co/<slug>/jobs` (keep the slug's case) |
| paycor | `https://recruitingbypaycor.com/career/CareerHome.action?clientId=<slug>` (the slug is the clientId) |
| career_site | `https://<host>/<path of the job pages>/` (`url` is the sitemap that lists them) |
| personio | `https://<slug>.jobs.personio.com` |
| pinpoint | `https://<slug>.pinpointhq.com` |
| quickin | `https://jobs.quickin.io/<slug>` |
| reachmee | `https://webNNN.reachmee.com/ext/<instance>/<customer>/main?site=<n>&validator=<hex>&lang=<code>` (the slug is this whole address) |
| recruitee | `https://<slug>.recruitee.com` |
| recruiterbox | `https://<slug>.recruiterbox.com` |
| rexx | `https://<portal host>` (the slug is this address) |
| recruiterflow | `https://recruiterflow.com/<slug>/jobs` |
| rippling | `https://ats.rippling.com/<slug>` |
| smartrecruiters | `https://jobs.smartrecruiters.com/<slug>` |
| solides | `https://<slug>.vagas.solides.com.br` |
| successfactors | `https://career.successfactors.com/...` |
| taleo | `https://<host>.taleo.net/careersection/...` |
| teamtailor | `https://<slug>.teamtailor.com` |
| traffit | `https://<slug>.traffit.com` |
| workable | `https://apply.workable.com/<slug>` |
| workday | `https://<host>.myworkdayjobs.com/<board>` |

> **Phenom is the exception.**
> `phenom.csv` carries `url,name,company_code,locale,country` because
> Phenom search endpoints are scoped per `(locale, country)` and we
> want to keep that wiring close to the tenant list. The publisher
> aggregate keeps only `name`/`slug`/`url` from this file (the rest
> stays in the per-ATS CSV).

When in doubt, look at the existing rows in the file you're editing —
the scraper accepts whatever shape is already there.

## Contributing

Open a PR adding the row(s) to the relevant `{ats}.csv`. Some
guidelines that keep merges clean:

- **One ATS per PR.** Avoid touching multiple files in one change.
- **Sort matters.** Files are roughly ASCII-sorted by `name` — drop
  your row in the right place to minimise diff churn.
- **No duplicates.** Search the file for the slug first; some
  companies use multiple ATSes (e.g. Eightfold + Workday) but each
  row should appear once per file.
- **CSV-quote names that contain commas** with double quotes:
  `"Foo, Bar Inc",https://foo.bamboohr.com/careers`.
- **One row = one tenant.** A company that runs two separate Workday
  boards (e.g. corporate + retail) gets two rows.

The scrapers also discover tenants automatically from public
indexes — but those passes don't catch everything, and a manual PR is
often the fastest way to add a long-tail company.

## Notes

- These CSVs are currently the source of truth for the public
  pipeline. The scraper code lives in
  [`src/ats_scrapers/scrapers/`](../src/ats_scrapers/scrapers/).
- A few ATSes (`tesla`, `meta`) require a real browser and don't ship
  a tenant list — they'll come back here once the optional browser
  backend ships in 0.2.
- Public-sector aggregators (`bundesagentur`, `arbetsformedlingen`,
  `eures`, `usajobs`) and direct-posting jobboards (`remoteok`,
  `ycombinator`, `wellfound`, …) are single-tenant — no CSV here.
