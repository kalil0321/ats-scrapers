# Provider Description Matrix

This table covers the 123 providers listed below.
`API/feed` means the data comes from a machine-readable endpoint such as JSON,
XML, RSS, GraphQL, or a markdown endpoint. `HTML` means the scraper parses a
page/rendered page rather than a structured job payload.

| Provider | Has description? | Is description 2 steps? | Job fetch: API / HTML? | Description: API / HTML? |
|---|---:|---:|---|---|
| `applitrack` | Yes | No | HTML in public JavaScript response | HTML |
| `apploi` | Yes | No | XML sitemap + HTML (JSON-LD) | HTML (JSON-LD) |
| `amazon` | Yes | No | API | API |
| `apple` | Yes | No | API | API |
| `applicantstack` | Yes | Yes | HTML | HTML (JSON-LD), else the page |
| `arbetsformedlingen` | Yes | No | API | API |
| `ashby` | Yes | No | API | API |
| `avature` | Yes | Yes | HTML | HTML |
| `bamboohr` | Yes | Yes | HTML | API |
| `bending_spoons` | Yes | No | HTML with embedded JSON | HTML with embedded JSON |
| `betterteam` | Yes | No | XML sitemap + HTML (JSON-LD) | HTML (JSON-LD) |
| `bite` | Yes | No | XML sitemap + HTML (JSON-LD) | HTML (JSON-LD) |
| `bizneo` | Yes | Yes | HTML | HTML |
| `brassring` | Yes | No | API (session from the HTML search page) | API |
| `breezy` | Yes | Yes | API | HTML |
| `brightermonday` | Yes | No | HTML with embedded JSON | HTML with embedded JSON |
| `builtin` | Yes | No | HTML | HTML |
| `bundesagentur` | Yes | Yes | API | API |
| `careerplug` | Yes | When missing from the listing | HTML with embedded JSON | HTML with embedded JSON, else the page |
| `career_site` | Yes | No | XML sitemap + HTML (JSON-LD) | HTML (JSON-LD) |
| `catsone` | Yes | Yes | HTML (embedded data) | HTML (embedded data) |
| `clearcompany` | Yes | No | API/feed + HTML bootstrap | API/feed |
| `comeet` | Yes | No | HTML with embedded JSON | HTML with embedded JSON |
| `compleo` | Yes | No | XML sitemap + HTML (JSON-LD) | HTML (JSON-LD) |
| `concludis` | Yes | No | HTML list + JSON-LD | HTML list |
| `cornerstone` | Yes | For the layout only | API/feed + HTML bootstrap | API/feed, plain; `get_details`: API with the HTML |
| `coveto` | Yes | Yes | HTML | HTML (JSON-LD) |
| `crelate` | Yes | No | API/feed (RSS 2.0 XML) | API/feed (RSS 2.0 XML) |
| `dvinci` | Yes | No | API | API |
| `easycruit` | Yes | Yes | API/feed (XML) | API/feed (XML) |
| `edjoin` | Yes | No | XML sitemap + HTML (JSON-LD) | HTML (JSON-LD) |
| `eightfold` | Yes | Yes | API | API |
| `emply` | Yes | No | API | API |
| `eploy` | Yes | No | XML sitemap + HTML | HTML |
| `emploitic` | Yes | No | HTML with embedded JSON | HTML with embedded JSON |
| `factorial` | Yes | No | XML sitemap + HTML | HTML |
| `feishu_hire` | Yes | No | API | API |
| `eures` | When supplied | When missing from the listing | API/feed | Listing or detail API |
| `gem` | Yes | Yes | API/feed | API/feed |
| `getonbrd` | Yes | No | API/feed | API/feed |
| `google` | Yes | Yes | HTML | HTML |
| `gr8people` | Yes | No | XML sitemap + HTML (JSON-LD) | HTML (JSON-LD) |
| `greenhouse` | Yes | No | API/feed | API/feed |
| `greeting` | Yes | Yes | HTML with embedded JSON | HTML with embedded JSON |
| `gusto` | Yes | Yes | HTML | HTML (JSON-LD) |
| `harri` | Yes | Yes | API/feed | HTML (JSON-LD) |
| `herp` | Yes | Yes | HTML | HTML (JSON-LD) |
| `higherme` | Yes | No | API/feed (XML) | API/feed (XML / JSON detail) |
| `hireology` | Yes | No | API/feed | API/feed |
| `hiretrue` | Yes | Yes | API/feed | API/feed |
| `hiringthing` | Yes | Yes | HTML | HTML (JSON-LD) |
| `homerun` | Yes | When missing from the feed | API/feed | API/feed, else the job page (JSON-LD) |
| `isolved_hire` | Yes | Yes | API/feed | API/feed |
| `hrmos` | Yes | No | HTML | HTML |
| `icims` | Yes | Yes | HTML | HTML |
| `jibe` | Yes | No | API | API |
| `jazzhr` | Yes | Yes | HTML | HTML |
| `jd` | Yes | No | API/feed | API/feed |
| `jobbankca` | When supplied | Yes, on demand | HTML | Public posting HTML |
| `jobberman` | Yes | No | HTML with embedded JSON | HTML with embedded JSON |
| `jobscore` | Yes | No | API/feed (JSON) | API/feed (JSON) |
| `jobtoolz` | Yes | Yes | HTML with embedded JSON | HTML, else JSON-LD (dates and place from JSON-LD) |
| `jobsch` | Yes | When the listing lacks a body | API | Vacancy API, then the original posting HTML or its JSON-LD |
| `join_com` | Yes | Yes | HTML | HTML |
| `kallidus` | Yes | Yes | HTML | HTML (JSON-LD) |
| `keka` | Yes | No | HTML bootstrap + API | API |
| `lever` | Yes | No | API | API |
| `magnit` | Yes | No | API | API |
| `manatal` | Yes | No | API | API |
| `manfred` | Yes | Yes | API/feed | API/feed |
| `mycareersfuture` | Yes | No | API | API |
| `mercor` | Yes | No | API/feed | API/feed |
| `meta` | Yes | When the listing omits sections | GraphQL via browser | Listing sections or posting JSON-LD |
| `neogov` | Yes | No | API/feed (RSS 2.0 XML) | API/feed (RSS 2.0 XML) |
| `onapply` | Yes | Yes | API/feed | HTML (JSON-LD) |
| `onlyfy` | Yes | Yes | HTML | HTML (JSON-LD) |
| `oracle` | Yes | Yes | API/feed | API/feed |
| `pandape` | Yes | Yes | HTML | HTML (JSON-LD) |
| `paradox` | Yes | No | XML sitemap + HTML (JSON-LD) | HTML (JSON-LD) |
| `paradox_olivia` | No | No | API | None (the list gives only a preview) |
| `paycom` | Yes | Yes | HTML bootstrap + API | API |
| `paycor` | Yes | No | API/feed (Atom XML) | API/feed (Atom XML) |
| `peopleadmin` | Yes | Yes | HTML | HTML |
| `personio` | Yes | Yes | API | HTML |
| `phenom` | Yes | No | API/feed + HTML bootstrap | API/feed |
| `pingan` | Yes | No | API/feed | API/feed |
| `pinpoint` | Yes | No | API/feed | API/feed |
| `programathor` | Yes | Yes | HTML | HTML |
| `quickin` | Yes | No | API/feed | API/feed |
| `reachmee` | Yes | Yes | HTML | HTML |
| `recruitee` | Yes | No | API/feed | API/feed |
| `recruiterbox` | Yes | No | API/feed | API/feed |
| `recruiterflow` | Yes | Yes | HTML with embedded JSON | HTML (JSON-LD) |
| `refline` | Yes | No | XML sitemaps + HTML (JSON-LD) | HTML (JSON-LD) |
| `remoteok` | Yes | No | API/feed | API/feed |
| `rexx` | Yes | Yes | API/feed | HTML (JSON-LD) |
| `rippling` | Yes | Yes | API/feed | API/feed |
| `shopify` | Yes | Yes | HTML with embedded JSON | HTML (schema.org microdata) |
| `smartrecruiters` | Yes | Yes | API/feed | API/feed |
| `softgarden` | Yes | No | API/feed | API/feed |
| `solides` | Yes | No | API/feed | API/feed |
| `successfactors` | Yes | No | API/feed (RSS/XML) | API/feed (RSS/XML) |
| `taiwanjobs` | Yes | No | API/feed (XML) | API/feed (XML) |
| `talentbrew` | Yes | Yes | API (HTML fragment), or XML sitemap + HTML where robots.txt closes the search | HTML (JSON-LD, else the page) |
| `talentio` | Yes | Yes | HTML bootstrap | HTML (JSON-LD) |
| `talentsoft` | Yes | Yes | HTML | HTML |
| `taleo` | Yes | Yes | HTML | HTML |
| `taleo_enterprise` | Yes | Yes | API/feed | HTML |
| `teaching_vacancies` | Yes | No | API | API |
| `teamtailor` | Yes | No | API/feed (RSS/XML) | API/feed (RSS/XML) |
| `tesla` | Yes | Yes | API/feed / browser | API/feed |
| `thehub` | Yes | No | API/feed | API/feed |
| `tiktok` | Yes | No | API/feed | API/feed |
| `traffit` | Yes | No | API/feed | API/feed |
| `uber` | Yes | No | API/feed | API/feed |
| `wanted` | Yes | Yes | API/feed | API/feed |
| `wantedly` | Yes | No | API/feed | API/feed |
| `wellfound` | Yes | No | HTML with embedded JSON | HTML with embedded JSON |
| `weworkremotely` | Yes | No | API/feed (RSS/XML) | API/feed (RSS/XML) |
| `workable` | Yes | When the widget omits the body | XML feed or widget API | XML feed or expanded widget, with detail JSON then Markdown as widget fallbacks |
| `workday` | Yes | Yes | API/feed | API/feed |
| `zoho_recruit` | Yes | Yes, when missing from the listing | HTML with embedded JSON | HTML with embedded JSON (listing or job page) |
| `ycombinator` | Yes | When the listing lacks role text | Companies API and embedded listings | Embedded listing or structured posting HTML |
