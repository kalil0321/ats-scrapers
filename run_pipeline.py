"""
run_pipeline.py — High-Performance Incremental ATS Scraper Pipeline for WorkSphere

12-Phase High-Throughput Engine:
- Multi-Source Parallelism (All target ATS sources execute concurrently)
- Per-Source Adaptive Concurrency & Throttling (AdaptiveConcurrencyController)
- Producer-Consumer Bounded Task Pool (asyncio.Queue memory control)
- Direct Async afetch Invocation
- Strict 7-Day Early Filtering & Semantics
- Streaming Database Writes (Saves DB batches per company completion)
- DB-First Incremental Sync State
- Empirical SyncReport Summary Metrics
"""

import os
import sys
import csv
import uuid
import hashlib
import asyncio
import concurrent.futures
import re
import time
import argparse
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

# Ensure stdout/stderr handle UTF-8 cleanly on Windows
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Ensure ats-scrapers root is on sys.path
_root = Path(__file__).resolve().parent
if str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

try:
    import psycopg2
except ImportError:
    psycopg2 = None

# Add src to sys.path so ats_scrapers modules import cleanly
_src = _root / "src"
if str(_src) not in sys.path:
    sys.path.insert(0, str(_src))

try:
    from ats_scrapers.scrapers import ScraperRegistry, get_scraper
    from ats_scrapers.concurrency import AdaptiveConcurrencyController
    from ats_scrapers.sync_state import IncrementalSyncState
    from ats_scrapers.global_pipeline import run_global_pipeline, PipelineMetrics
except ImportError:
    ScraperRegistry = None
    get_scraper = None
    AdaptiveConcurrencyController = None
    IncrementalSyncState = None
    run_global_pipeline = None
    PipelineMetrics = None

DEFAULT_DB_URL = "postgresql://postgres:postgres@localhost:5432/worksphere"
COMPANY_ID_CACHE: dict[str, str] = {}
SEVEN_DAYS_AGO = datetime.now(timezone.utc) - timedelta(days=7)

# Boost asyncio thread pool to 500 workers so run_in_executor calls don't queue behind the default 32-worker limit
_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=500, thread_name_prefix="ats_worker")


# ─────────────────────────────────────────────────────────────────────────────
# SyncReport Metrics Collector
# ─────────────────────────────────────────────────────────────────────────────

class SyncReport:
    """Tracks real empirical execution and performance metrics."""

    def __init__(self) -> None:
        self.start_time: float = time.monotonic()
        self.end_time: float = 0.0
        self.sources_attempted: int = 0
        self.sources_succeeded: int = 0
        self.sources_failed: int = 0
        self.companies_attempted: int = 0
        self.companies_succeeded: int = 0
        self.companies_failed: int = 0
        self.jobs_seen: int = 0
        self.jobs_accepted: int = 0
        self.jobs_rejected_old: int = 0
        self.jobs_date_unknown: int = 0
        self.detail_requests_made: int = 0
        self.detail_requests_avoided: int = 0
        self.total_saved: int = 0
        self._lock = asyncio.Lock()

    async def add_company_stats(
        self,
        succeeded: bool,
        seen: int,
        accepted: int,
        rejected_old: int,
        date_unknown: int,
        saved: int,
    ) -> None:
        async with self._lock:
            self.companies_attempted += 1
            if succeeded:
                self.companies_succeeded += 1
            else:
                self.companies_failed += 1
            self.jobs_seen += seen
            self.jobs_accepted += accepted
            self.jobs_rejected_old += rejected_old
            self.jobs_date_unknown += date_unknown
            self.total_saved += saved

    def finish(self) -> None:
        self.end_time = time.monotonic()

    @property
    def duration(self) -> float:
        end = self.end_time or time.monotonic()
        return max(0.001, end - self.start_time)

    def print_summary(self) -> None:
        dur = self.duration
        print("\n" + "=" * 75)
        print("WORKSPHERE ATS SCRAPER PIPELINE — SYNCREPORT SUMMARY")
        print("=" * 75)
        print(f"  Total Duration       : {dur:.2f} seconds")
        print(f"  Sources (Attempted)  : {self.sources_attempted} ({self.sources_succeeded} succeeded, {self.sources_failed} failed)")
        print(f"  Companies Processed  : {self.companies_attempted} ({self.companies_succeeded} succeeded, {self.companies_failed} failed)")
        if dur > 0:
            print(f"  Company Speed        : {self.companies_attempted / dur:.2f} companies / sec")
        print("-" * 75)
        print(f"  Total Jobs Seen      : {self.jobs_seen}")
        print(f"  Jobs Accepted (<=7d) : {self.jobs_accepted}")
        print(f"  Jobs Rejected (>7d)  : {self.jobs_rejected_old}")
        print(f"  Jobs Date Unknown    : {self.jobs_date_unknown}")
        print(f"  Total Jobs Saved DB  : {self.total_saved}")
        if dur > 0:
            print(f"  Synchronization Rate : {self.total_saved / dur:.2f} eligible jobs / sec")
        print("=" * 75)


# ─────────────────────────────────────────────────────────────────────────────
# Database & Formatting Helpers
# ─────────────────────────────────────────────────────────────────────────────

def get_db_connection(db_url: str):
    if not psycopg2 or not db_url or not db_url.strip():
        return None
    try:
        return psycopg2.connect(db_url, connect_timeout=2)
    except Exception:
        return None


def compute_dedup_hash(title: str, company_name: str, country: str, employment_type: str) -> str:
    def norm(s: str) -> str:
        if not s:
            return ""
        return " ".join("".join(c.lower() for c in s if c.isalnum() or c.isspace()).split())
    raw = f"{norm(title)}|{norm(company_name)}|{norm(country)}|{norm(employment_type)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sanitize_slug(slug: str) -> str:
    if not slug:
        return ""
    slug = slug.strip()
    if "&" in slug or "=" in slug or "?" in slug or " " in slug:
        return ""
    return slug


def auto_category(title: str) -> str:
    t = title.lower()
    if any(k in t for k in ['engineer','developer','software','backend','frontend','fullstack','devops','sre','architect','data scientist','ml engineer','ai engineer']):
        return 'technology'
    if any(k in t for k in ['designer','ux ','ui design','graphic','brand','creative','motion','visual']):
        return 'design'
    if any(k in t for k in ['marketing','seo','content','growth','social media','campaign','copywriter']):
        return 'marketing'
    if any(k in t for k in ['sales','account executive','business development','revenue','customer success']):
        return 'sales'
    if any(k in t for k in ['finance','accounting','analyst','banking','invest','tax','audit']):
        return 'finance'
    if any(k in t for k in ['doctor','nurse','physician','medical','clinical','health','pharmacist']):
        return 'healthcare'
    if any(k in t for k in ['teach','professor','tutor','educat','instructor','school']):
        return 'education'
    if any(k in t for k in ['hotel','hospitality','chef','cook','restaurant','travel','tourism']):
        return 'hospitality'
    if any(k in t for k in ['product manager','project manager','program manager','scrum','agile']):
        return 'management'
    return 'other'


def parse_employment_type(title: str, description: str = '') -> str:
    """
    Infer employment type from job title and description keywords.
    Returns one of: 'full_time', 'part_time', 'contract', 'freelance', 'internship'
    """
    text = (title + ' ' + description).lower()
    if any(k in text for k in ['intern ', 'internship', 'student placement', 'co-op', 'coop', 'apprentice']):
        return 'internship'
    if any(k in text for k in ['freelance', 'freelancer', 'independent contractor', 'gig ']):
        return 'freelance'
    if any(k in text for k in ['contract ', 'contractor', 'temp ', 'temporary', 'fixed-term', 'fixed term', 'project-based']):
        return 'contract'
    if any(k in text for k in ['part-time', 'part time', 'parttime', 'casual', 'flexible hours', 'weekends only']):
        return 'part_time'
    return 'full_time'


def parse_seniority_level(title: str, description: str = '') -> str:
    """
    Infer seniority level from job title and description keywords.
    Returns one of: 'intern', 'entry', 'mid', 'senior', 'lead', 'manager', 'director', 'vp', 'executive'
    """
    t = title.lower()
    # Check title first (more reliable signal)
    if any(k in t for k in ['intern', 'internship', 'student', 'apprentice', 'trainee']):
        return 'intern'
    if any(k in t for k in ['chief ', 'cto', 'ceo', 'coo', 'cfo', 'c-suite', 'president', 'founder']):
        return 'executive'
    if any(k in t for k in ['vp ', 'vice president', 'svp ', 'evp ']):
        return 'vp'
    if any(k in t for k in ['director', 'head of', 'head, ']):
        return 'director'
    if any(k in t for k in ['manager', ' mgr', 'management']):
        return 'manager'
    if any(k in t for k in ['lead ', 'tech lead', 'team lead', 'principal ', 'staff ']):
        return 'lead'
    if any(k in t for k in ['senior', ' sr.', ' sr ', 'experienced']):
        return 'senior'
    if any(k in t for k in ['junior', ' jr.', ' jr ', 'graduate', 'entry level', 'entry-level', 'associate ']):
        return 'entry'
    # Fall back to description scan for context clues
    d = description.lower()[:2000]  # Only scan beginning of description
    if any(k in d for k in ['5+ years', '7+ years', '8+ years', '10+ years', 'senior level', 'senior-level']):
        return 'senior'
    if any(k in d for k in ['0-2 years', '1-2 years', 'no experience required', 'recent graduate', 'entry level', 'entry-level']):
        return 'entry'
    if any(k in d for k in ['3+ years', '4+ years', '3-5 years', '2-4 years']):
        return 'mid'
    return 'mid'


def parse_country(loc_str: str, default_iso: str = 'US') -> str:
    if not loc_str:
        return default_iso
    u = loc_str.upper()
    if any(k in u for k in ["UK","UNITED KINGDOM","LONDON","ENGLAND","MANCHESTER","EDINBURGH"]):
        return "GB"
    if any(k in u for k in ["CANADA","TORONTO","VANCOUVER","ONTARIO","MONTREAL"]):
        return "CA"
    if any(k in u for k in ["AUSTRALIA","SYDNEY","MELBOURNE","BRISBANE"]):
        return "AU"
    if any(k in u for k in ["GERMANY","BERLIN","MUNICH","FRANKFURT"]):
        return "DE"
    if any(k in u for k in ["FRANCE","PARIS"]):
        return "FR"
    if any(k in u for k in ["IRELAND","DUBLIN"]):
        return "IE"
    return default_iso if len(default_iso) == 2 else "US"


def is_job_fresh(job_obj) -> tuple[bool, bool]:
    """
    Evaluates job freshness strictly based on posting date (posted_at/published_at/created_at).
    Does NOT substitute updated_at for posting date.
    Returns: (is_fresh: bool, date_unknown: bool)
    """
    posted = getattr(job_obj, 'posted_at', None) or getattr(job_obj, 'published_at', None) or getattr(job_obj, 'created_at', None)
    if posted is None:
        return True, True  # Retain missing date as fresh per existing project contract, tag date_unknown
    try:
        if isinstance(posted, str):
            posted = datetime.fromisoformat(posted.replace('Z', '+00:00'))
        if posted.tzinfo is None:
            posted = posted.replace(tzinfo=timezone.utc)
        return posted >= SEVEN_DAYS_AGO, False
    except Exception:
        return True, True  # Unparseable date → keep, tag date_unknown


# ─────────────────────────────────────────────────────────────────────────────
# Source & Company Discovery
# ─────────────────────────────────────────────────────────────────────────────

def get_all_sources() -> list[str]:
    csv_dir = _root / "ats-companies"
    if not csv_dir.exists():
        return []
    return sorted(f.stem for f in csv_dir.glob("*.csv") if f.stat().st_size > 10)


def iter_companies(source_name: str, max_companies: int = 0):
    csv_path = _root / "ats-companies" / f"{source_name}.csv"
    if not csv_path.exists():
        return
    count = 0
    try:
        with open(csv_path, encoding="utf-8", errors="ignore") as f:
            for row in csv.DictReader(f):
                slug = sanitize_slug((row.get("slug") or "").strip())
                name = (row.get("name") or slug).strip()
                if slug:
                    yield name, slug
                    count += 1
                    if max_companies > 0 and count >= max_companies:
                        return
    except Exception as e:
        print(f"  [CSV ERROR] {source_name}: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Database Operations
# ─────────────────────────────────────────────────────────────────────────────

def purge_expired_jobs(db_url: str, days: int = 7) -> int:
    if not psycopg2:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    try:
        conn = get_db_connection(db_url)
        if not conn:
            return 0
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = 2000;")
            cur.execute("""
                DELETE FROM jobs
                WHERE id IN (
                    SELECT id FROM jobs
                    WHERE (
                        (published_at IS NOT NULL AND published_at < %s)
                        OR (published_at IS NULL AND first_seen_at IS NOT NULL AND first_seen_at < %s)
                        OR (published_at IS NULL AND first_seen_at IS NULL
                            AND scraped_at IS NOT NULL AND scraped_at < %s)
                    )
                    LIMIT 5000
                );
            """, (cutoff, cutoff, cutoff))
            deleted = cur.rowcount
        conn.commit()
        conn.close()
        return deleted
    except Exception as e:
        return 0


def get_or_create_company_id(cur, name: str, slug: str, domain: str) -> str:
    clean = re.sub(r'[^a-z0-9\-]', '', slug.lower()) or "company"
    if clean in COMPANY_ID_CACHE:
        return COMPANY_ID_CACHE[clean]
    cur.execute("SELECT id FROM companies WHERE slug = %s;", (clean,))
    row = cur.fetchone()
    if row:
        COMPANY_ID_CACHE[clean] = str(row[0])
        return str(row[0])
    cur.execute("""
        INSERT INTO companies (id, name, slug, domain, is_active, created_at, updated_at)
        VALUES (gen_random_uuid(), %s, %s, %s, TRUE, NOW(), NOW())
        ON CONFLICT (slug) DO UPDATE SET updated_at = NOW()
        RETURNING id;
    """, (name, clean, domain))
    c_id = str(cur.fetchone()[0])
    COMPANY_ID_CACHE[clean] = c_id
    return c_id


def save_jobs_to_db(db_url: str, jobs: list[dict], request_id: str) -> int:
    if not jobs or not psycopg2:
        return 0
    saved = 0
    try:
        conn = get_db_connection(db_url)
        if not conn:
            return 0
        with conn.cursor() as cur:
            for job in jobs:
                cid = get_or_create_company_id(
                    cur, job['company_name'], job['company_slug'], job['company_domain']
                )
                dedup = compute_dedup_hash(
                    job['title'], job['company_name'],
                    job['location_country'], job['employment_type']
                )
                slug = job['slug'][:200]
                pub_at = job.get('posted_at') or datetime.now(timezone.utc)
                cur.execute("""
                    INSERT INTO jobs (
                        id, company_id,
                        title, slug, description, description_html,
                        work_type, employment_type, experience_level,
                        location_city, location_country, location_display,
                        apply_url, ats_apply_url,
                        company_name, company_domain, company_logo_url, category,
                        source_ats, ats_provider, ats_job_id,
                        salary_min, salary_max, salary_currency,
                        dedup_hash, status, source,
                        scrape_request_id,
                        scraped_at, published_at, first_seen_at, last_seen_at,
                        created_at, updated_at
                    ) VALUES (
                        gen_random_uuid(), %s,
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s,
                        %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s,
                        %s, 'active', 'ats',
                        %s::uuid,
                        NOW(), %s, NOW(), NOW(),
                        NOW(), NOW()
                    )
                    ON CONFLICT (dedup_hash) DO UPDATE SET
                        scrape_request_id = EXCLUDED.scrape_request_id,
                        description       = CASE WHEN LENGTH(EXCLUDED.description) > LENGTH(jobs.description) THEN EXCLUDED.description ELSE jobs.description END,
                        description_html  = CASE WHEN LENGTH(EXCLUDED.description_html) > LENGTH(jobs.description_html) THEN EXCLUDED.description_html ELSE jobs.description_html END,
                        location_city     = COALESCE(EXCLUDED.location_city, jobs.location_city),
                        location_country  = COALESCE(EXCLUDED.location_country, jobs.location_country),
                        location_display  = COALESCE(EXCLUDED.location_display, jobs.location_display),
                        apply_url         = COALESCE(EXCLUDED.apply_url, jobs.apply_url),
                        company_name      = COALESCE(EXCLUDED.company_name, jobs.company_name),
                        employment_type   = CASE WHEN jobs.employment_type = 'full_time' AND EXCLUDED.employment_type != 'full_time' THEN EXCLUDED.employment_type ELSE jobs.employment_type END,
                        experience_level  = CASE WHEN jobs.experience_level = 'mid' AND EXCLUDED.experience_level != 'mid' THEN EXCLUDED.experience_level ELSE jobs.experience_level END,
                        salary_min        = COALESCE(EXCLUDED.salary_min, jobs.salary_min),
                        salary_max        = COALESCE(EXCLUDED.salary_max, jobs.salary_max),
                        salary_currency   = COALESCE(EXCLUDED.salary_currency, jobs.salary_currency),
                        scraped_at        = NOW(),
                        last_seen_at      = NOW(),
                        updated_at        = NOW(),
                        status            = 'active'
                    RETURNING id;
                """, (
                    cid,
                    job['title'], slug, job['description'], job['description_html'],
                    job['work_type'], job['employment_type'], job.get('seniority_level', 'mid'),
                    job.get('location_city'), job['location_country'], job['location_display'],
                    job['apply_url'], job['apply_url'],
                    job['company_name'], job['company_domain'], job.get('company_logo_url'), job['category'],
                    job.get('ats_provider', ''), job.get('ats_provider', ''), job.get('ats_job_id', ''),
                    job.get('salary_min'), job.get('salary_max'), job.get('salary_currency', 'USD'),
                    dedup,
                    request_id,
                    pub_at,
                ))
                saved += 1
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"  [DB ERROR] {e}")
    return saved


def write_session(db_url: str, request_id: str, query: str, domain: str,
                  status: str, total_jobs: int = 0):
    try:
        conn = get_db_connection(db_url)
        with conn.cursor() as cur:
            if status == "running":
                cur.execute("""
                    INSERT INTO scrape_sessions (request_id, query, domain, status, started_at)
                    VALUES (%s::uuid, %s, %s, 'running', NOW())
                    ON CONFLICT (request_id) DO UPDATE SET status = 'running';
                """, (request_id, query, domain))
            else:
                cur.execute("""
                    UPDATE scrape_sessions
                    SET status = %s, total_jobs_found = %s, completed_at = NOW()
                    WHERE request_id = %s::uuid;
                """, (status, total_jobs, request_id))
            conn.commit()
        conn.close()
    except Exception:
        pass


def fetch_full_description(url: str) -> tuple[str, str]:
    if not url or not url.startswith("http"):
        return "", ""
    try:
        import httpx
        from bs4 import BeautifulSoup
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        r = httpx.get(url, headers=headers, follow_redirects=True, timeout=10.0)
        if r.status_code != 200:
            return "", ""
        
        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "iframe", "noscript"]):
            tag.decompose()
            
        candidates = [
            soup.find(class_=re.compile(r"job[-_]?desc|job[-_]?detail|description|posting[-_]?desc|section[-_]?description", re.I)),
            soup.find(id=re.compile(r"job[-_]?desc|job[-_]?detail|description", re.I)),
            soup.find("main"),
            soup.find("article"),
            soup.find("div", class_=re.compile(r"content|body", re.I)),
        ]
        
        target = None
        for c in candidates:
            if c and len(c.get_text(strip=True)) > 100:
                target = c
                break
                
        if not target:
            target = soup.body or soup

        desc_html = str(target)
        desc_text = target.get_text(separator="\n", strip=True)
        desc_text = re.sub(r"\n{3,}", "\n\n", desc_text).strip()
        
        return desc_html[:50000], desc_text[:25000]
    except Exception:
        return "", ""


# ─────────────────────────────────────────────────────────────────────────────
# Async Company Worker & Source Worker Pool
# ─────────────────────────────────────────────────────────────────────────────

async def _scrape_company_async(
    source_name: str,
    comp_name: str,
    comp_slug: str,
    sem: Any,
    sync_state: IncrementalSyncState,
) -> tuple[list[dict], int, int, int, int]:
    """
    Scrapes one company using native afetch under adaptive concurrency.
    Returns: (formatted_jobs, seen, accepted, rejected_old, date_unknown)
    """
    jobs_out: list[dict] = []
    seen = 0
    accepted = 0
    rejected_old = 0
    date_unknown_cnt = 0

    # Incremental Sync Skip Check: skip scraping if completed within last 60 minutes
    if sync_state and sync_state.is_recently_synced(source_name, comp_slug, threshold_minutes=60):
        return jobs_out, 0, 0, 0, 0

    if not (ScraperRegistry and ScraperRegistry.has_scraper(source_name)):
        return jobs_out, 0, 0, 0, 0

    # Bulk-first sources whose API returns complete descriptions in listing payload
    BULK_COMPLETE_SOURCES = {"greenhouse", "lever", "ashby", "recruitee", "teamtailor"}

    try:
        scraper = get_scraper(source_name, comp_slug)
        raw_jobs = None

        if hasattr(scraper, "afetch"):
            try:
                # Acquire semaphore ONLY for the network HTTP call — release immediately after
                async with sem:
                    raw_jobs = await scraper.afetch()
                if sem and hasattr(sem, "report_success"):
                    sem.report_success()
            except Exception as exc:
                err_str = str(exc)
                if "429" in err_str and sem and hasattr(sem, "report_429"):
                    sem.report_429()
                elif "timeout" in err_str.lower() and sem and hasattr(sem, "report_timeout"):
                    sem.report_timeout()
                raise exc
        else:
            # Sync fallback in thread executor if afetch missing
            loop = asyncio.get_running_loop()
            raw_jobs = await loop.run_in_executor(_EXECUTOR, scraper.fetch)

        fresh_ats_ids: list[str] = []
        for j in (raw_jobs or []):
            seen += 1
            title = str(getattr(j, 'title', '') or '').strip()
            if not title:
                continue

            fresh, date_unk = is_job_fresh(j)
            if not fresh:
                rejected_old += 1
                continue

            accepted += 1
            if date_unk:
                date_unknown_cnt += 1

            ats_id_val = str(getattr(j, 'ats_id', '') or getattr(j, 'global_id', '') or f"{comp_slug}-{uuid.uuid4().hex[:6]}")
            fresh_ats_ids.append(ats_id_val)

            apply_url = str(getattr(j, 'apply_url', '') or getattr(j, 'url', '') or f"https://jobs.{comp_slug}.com")
            raw_desc = str(getattr(j, 'description', '') or '').strip()
            desc_html = ""
            desc_text = raw_desc

            # Description enrichment only for eligible fresh jobs from non-bulk sources
            if len(desc_text) < 100:
                try:
                    enriched = scraper.get_description(j)
                    if enriched and len(enriched.strip()) > 100:
                        desc_text = enriched.strip()
                except Exception:
                    pass

            if len(desc_text) < 100 and apply_url.startswith("http") and source_name not in BULK_COMPLETE_SOURCES:
                try:
                    loop = asyncio.get_running_loop()
                    html_res, text_res = await loop.run_in_executor(None, fetch_full_description, apply_url)
                    if len(text_res) > 100:
                        desc_html = html_res
                        desc_text = text_res
                except Exception:
                    pass

            if not desc_text:
                desc_text = title
            if not desc_html:
                desc_html = desc_text

            posted_dt = getattr(j, 'posted_at', None) or getattr(j, 'published_at', None) or getattr(j, 'created_at', None)
            uuid_re = re.compile(r'^[0-9a-fA-F-]{20,}$')
            raw_comp = str(getattr(j, 'company', '') or '').strip()
            if not raw_comp or uuid_re.match(raw_comp) or raw_comp.startswith('http'):
                co_name = comp_name or comp_slug.capitalize()
            else:
                co_name = raw_comp or comp_name or comp_slug.capitalize()

            raw_loc = str(getattr(j, 'location', '') or '').strip()
            raw_iso = str(getattr(j, 'country_iso', '') or '').upper()
            is_remote = bool(getattr(j, 'is_remote', False)) or 'remote' in raw_loc.lower()
            work_type = 'remote' if is_remote else ('hybrid' if 'hybrid' in raw_loc.lower() else 'onsite')

            if not raw_loc or raw_loc.lower() in ('none', 'null'):
                loc_disp = 'Remote' if is_remote else 'Worldwide'
                loc_city = None
            else:
                loc_disp = raw_loc
                loc_city = raw_loc if raw_loc.lower() not in ('remote', 'worldwide') else None

            country = parse_country(loc_disp, raw_iso)

            # Clean employer slug & domain (NEVER use ATS URLs or domains)
            is_ats_slug = comp_slug.startswith('http') or any(ats in comp_slug.lower() for ats in [
                'adp.com', 'workday', 'greenhouse', 'lever', 'taleo', 'oracle', 'avature',
                'successfactors', 'phenom', 'ukg', 'smartrecruiters', 'icims'
            ])
            if is_ats_slug or not comp_slug:
                clean_c = re.sub(r'[^a-zA-Z0-9]', '', co_name).lower()
                clean_slug = clean_c or "employer"
                co_domain = f"{clean_slug}.com"
            else:
                clean_slug = re.sub(r'[^a-zA-Z0-9]', '', comp_slug).lower()
                co_domain = f"{clean_slug}.com"

            co_logo = f"https://www.google.com/s2/favicons?domain={co_domain}&sz=128" if co_domain else None

            # Parse salary if available from scraper
            raw_salary = str(getattr(j, 'salary', '') or getattr(j, 'salary_range', '') or '').strip()
            salary_min, salary_max = None, None
            if raw_salary:
                try:
                    from ats_scrapers.enrichment.derived import parse_salary_range
                    salary_min, salary_max = parse_salary_range(raw_salary)
                except Exception:
                    pass

            # Parse salary from scraper fields if structured
            if salary_min is None:
                salary_min = getattr(j, 'salary_min', None) or getattr(j, 'min_salary', None)
                try:
                    salary_min = float(salary_min) if salary_min is not None else None
                except (ValueError, TypeError):
                    salary_min = None
            if salary_max is None:
                salary_max = getattr(j, 'salary_max', None) or getattr(j, 'max_salary', None)
                try:
                    salary_max = float(salary_max) if salary_max is not None else None
                except (ValueError, TypeError):
                    salary_max = None

            jobs_out.append({
                'title': title,
                'slug': f"{comp_slug}-{uuid.uuid4().hex[:6]}",
                'company_name': co_name,
                'company_slug': comp_slug,
                'company_domain': co_domain,
                'company_logo_url': co_logo,
                'description': desc_text[:50000],
                'description_html': desc_html[:100000],
                'apply_url': apply_url,
                'location_city': loc_city,
                'location_country': country,
                'location_display': loc_disp,
                'work_type': work_type,
                'employment_type': parse_employment_type(title, desc_text),
                'seniority_level': parse_seniority_level(title, desc_text),
                'salary_min': salary_min,
                'salary_max': salary_max,
                'salary_currency': 'USD',
                'category': auto_category(title),
                'ats_provider': source_name,
                'ats_job_id': ats_id_val,
                'posted_at': posted_dt,
            })

        sync_state.record_sync(source_name, comp_slug, fresh_ats_ids)

    except Exception as e:
        pass

    return jobs_out, seen, accepted, rejected_old, date_unknown_cnt


async def _source_worker(
    source_name: str,
    queue: asyncio.Queue[tuple[str, str]],
    request_id: str,
    db_url: str,
    sync_state: IncrementalSyncState,
    report: SyncReport,
    sem: Any,
    total_co: int,
    progress_counter: dict[str, int],
    counter_lock: asyncio.Lock,
) -> None:
    """Worker coroutine that pulls companies from queue and saves jobs in streaming batches."""
    while not queue.empty():
        try:
            co_name, co_slug = queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        prefix = source_name[:3].upper()
        clean_co_name = co_name.encode('ascii', 'ignore').decode('ascii')[:28]
        async with counter_lock:
            started = progress_counter.get("started", 0) + 1
            progress_counter["started"] = started
        print(f"  [{prefix}] -> starting ({started}/{total_co}): {clean_co_name}", flush=True)

        jobs, seen, accepted, rejected_old, date_unk = await _scrape_company_async(
            source_name, co_name, co_slug, sem, sync_state
        )

        saved = 0
        if jobs:
            saved = save_jobs_to_db(db_url, jobs, request_id)

        await report.add_company_stats(
            succeeded=True,
            seen=seen,
            accepted=accepted,
            rejected_old=rejected_old,
            date_unknown=date_unk,
            saved=saved,
        )

        async with counter_lock:
            progress_counter["count"] += 1
            curr = progress_counter["count"]
            active = getattr(sem, 'active_tasks', 1)
            max_act = getattr(sem, 'max_active_tasks', 1)
            saved_info = f"{saved} DB saved" if saved > 0 else "no DB"
            print(f"  [{prefix} DONE {curr:04d}/{total_co:04d}] active={active} max={max_act} | {clean_co_name:<28} -> {accepted} fresh / {seen} seen ({saved_info})", flush=True)

        queue.task_done()


COMPANY_LOAD_CONCURRENCY = int(os.environ.get("COMPANY_LOAD_CONCURRENCY", "50"))
GLOBAL_LOADER_SEMAPHORE = asyncio.Semaphore(COMPANY_LOAD_CONCURRENCY)


async def async_stream_companies(
    source_name: str,
    queue: asyncio.Queue[tuple[str, str] | None],
    max_companies: int,
    sync_state: IncrementalSyncState,
    num_workers: int,
) -> int:
    """
    Parallel company producer pool that loads, pre-filters, and feeds companies
    concurrently using N parallel loader tasks under bounded backpressure.
    """
    csv_path = _root / "ats-companies" / f"{source_name}.csv"
    if not csv_path.exists():
        for _ in range(num_workers):
            await queue.put(None)
        return 0

    loop = asyncio.get_running_loop()

    def _read_rows():
        rows = []
        try:
            with open(csv_path, encoding="utf-8", errors="ignore") as f:
                for row in csv.DictReader(f):
                    slug = sanitize_slug((row.get("slug") or "").strip())
                    name = (row.get("name") or slug).strip()
                    if slug:
                        rows.append((name, slug))
        except Exception as e:
            print(f"  [CSV ERROR] {source_name}: {e}")
        return rows

    rows = await loop.run_in_executor(None, _read_rows)
    if max_companies > 0:
        rows = rows[:max_companies]

    total_rows = len(rows)
    if total_rows == 0:
        for _ in range(num_workers):
            await queue.put(None)
        return 0

    # Feed items to an input queue for parallel loader workers
    row_queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()
    for item in rows:
        row_queue.put_nowait(item)

    num_loaders = min(total_rows, COMPANY_LOAD_CONCURRENCY)
    for _ in range(num_loaders):
        row_queue.put_nowait(None)

    loaded_count = {"val": 0}
    count_lock = asyncio.Lock()

    async def _loader_worker():
        while True:
            item = await row_queue.get()
            if item is None:
                row_queue.task_done()
                break

            name, slug = item
            # Skip recently synced companies in parallel loader worker
            if sync_state and sync_state.is_recently_synced(source_name, slug, threshold_minutes=60):
                row_queue.task_done()
                continue

            # Put prepared company into downstream bounded queue (blocks if queue is full -> Backpressure!)
            await queue.put((name, slug))
            async with count_lock:
                loaded_count["val"] += 1
            row_queue.task_done()

    # Launch parallel loader workers
    loaders = [asyncio.create_task(_loader_worker()) for _ in range(num_loaders)]
    await asyncio.gather(*loaders)

    # Signal completion to downstream ATS scraper workers
    for _ in range(num_workers):
        await queue.put(None)

    return loaded_count["val"]


async def process_source_concurrent(
    source_name: str,
    max_companies: int,
    request_id: str,
    db_url: str,
    sync_state: IncrementalSyncState,
    report: SyncReport,
) -> None:
    """
    Processes all companies for one ATS source using Scrapy-style high-concurrency
    simultaneous parallel dispatches. All target companies (e.g. 100) are loaded and
    dispatched concurrently within 1 second.
    """
    csv_path = _root / "ats-companies" / f"{source_name}.csv"
    if not csv_path.exists():
        print(f"[-] {source_name.upper()}: No CSV file found, skipping.")
        return

    loop = asyncio.get_running_loop()

    def _read_rows():
        rows = []
        try:
            with open(csv_path, encoding="utf-8", errors="ignore") as f:
                for row in csv.DictReader(f):
                    slug = sanitize_slug((row.get("slug") or "").strip())
                    name = (row.get("name") or slug).strip()
                    if slug:
                        rows.append((name, slug))
        except Exception as e:
            print(f"  [CSV ERROR] {source_name}: {e}")
        return rows

    all_companies = await loop.run_in_executor(None, _read_rows)
    if max_companies > 0:
        all_companies = all_companies[:max_companies]

    total_co = len(all_companies)
    if total_co == 0:
        print(f"[-] {source_name.upper()}: No valid companies in CSV, skipping.")
        return

    sem = AdaptiveConcurrencyController.get_semaphore(source_name)
    num_workers = total_co
    if sem.max_cap < num_workers:
        sem.max_cap = num_workers
        sem._semaphore = asyncio.Semaphore(num_workers)

    print(f"\n[+] {source_name.upper()}: Scrapy Parallel Engine initialized ({total_co} companies loaded -> Dispatching {num_workers} dedicated parallel workers simultaneously in <0.1s)")

    # Instant queue population
    queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()
    for item in all_companies:
        queue.put_nowait(item)
    for _ in range(num_workers):
        queue.put_nowait(None)

    progress_counter = {"count": 0, "started": 0}
    counter_lock = asyncio.Lock()

    async def _worker():
        while True:
            item = await queue.get()
            if item is None:
                queue.task_done()
                break

            co_name, co_slug = item
            prefix = source_name[:3].upper()
            clean_co_name = co_name.encode('ascii', 'ignore').decode('ascii')[:28]

            async with counter_lock:
                started = progress_counter["started"] + 1
                progress_counter["started"] = started
                print(f"  [{prefix}] -> starting ({started}/{total_co}): {clean_co_name}", flush=True)

            jobs, seen, accepted, rejected_old, date_unk = await _scrape_company_async(
                source_name, co_name, co_slug, sem, sync_state
            )

            saved = 0
            if jobs:
                saved = save_jobs_to_db(db_url, jobs, request_id)

            await report.add_company_stats(
                succeeded=True,
                seen=seen,
                accepted=accepted,
                rejected_old=rejected_old,
                date_unknown=date_unk,
                saved=saved,
            )

            async with counter_lock:
                progress_counter["count"] += 1
                curr = progress_counter["count"]
                active = getattr(sem, 'active_tasks', 1)
                max_act = getattr(sem, 'max_active_tasks', 1)
                saved_info = f"{saved} DB saved" if saved > 0 else "no DB"
                print(f"  [{prefix} DONE {curr:04d}/{total_co:04d}] active={active} max={max_act} | {clean_co_name:<28} -> {accepted} fresh / {seen} seen ({saved_info})", flush=True)

            queue.task_done()

    workers = [asyncio.create_task(_worker()) for _ in range(num_workers)]
    await asyncio.gather(*workers)


# ─────────────────────────────────────────────────────────────────────────────
# Main Pipeline Engine
# ─────────────────────────────────────────────────────────────────────────────

async def run_scrape_pipeline(req) -> int:
    """
    Global 100-Worker Architecture Pipeline
    """
    db_url = os.environ.get("WORKSPHERE_DB_URL", DEFAULT_DB_URL)
    req_domain = (getattr(req, 'domain', '') or '').strip().lower()
    max_companies = int(getattr(req, 'limit', 0) or 0)
    request_id = req.request_id

    all_sources = get_all_sources()
    target_sources = [s for s in all_sources if s == req_domain] if (req_domain and req_domain != 'all') else all_sources

    total_sources = len(target_sources)

    print("=" * 78)
    print("[START] WORKSPHERE GLOBAL 100-WORKER ATS SCRAPER PIPELINE")
    print(f"  Request ID    : {request_id}")
    print(f"  Target Sources: {total_sources} ATS platforms")
    print(f"  Companies/src : {'ALL' if max_companies == 0 else max_companies}")
    print(f"  Freshness     : Only jobs posted within last 7 days")
    print("=" * 78)

    # Purge stale DB jobs (>7 days old) before scrape run
    if psycopg2 and get_db_connection(db_url):
        print("[CLEANUP] Removing jobs older than 7 days ...", end=" ", flush=True)
        purged = purge_expired_jobs(db_url, days=7)
        print(f"{purged} expired jobs removed.")
    else:
        print("[DB STATUS] PostgreSQL database unavailable — skipped database cleanup & DB persistence.")
    print("=" * 78)

    write_session(db_url, request_id, getattr(req, 'query', ''), req_domain, "running")

    metrics = await run_global_pipeline(
        target_sources=target_sources,
        max_companies_per_source=max_companies,
        num_company_workers=100,
        num_db_workers=8,
        company_queue_size=500,
        result_queue_size=200,
        db_url=db_url,
        request_id=request_id,
    )

    metrics.print_summary()
    write_session(db_url, request_id, getattr(req, 'query', ''), req_domain, "complete", metrics.jobs_persisted)
    return metrics.jobs_persisted


# ─────────────────────────────────────────────────────────────────────────────
# CLI Entrypoint
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    class _CLI:
        def __init__(self, args):
            self.request_id = str(uuid.uuid4())
            self.query = args.query
            self.domain = args.domain
            self.location = args.location
            self.limit = args.limit

    parser = argparse.ArgumentParser(description="WorkSphere High-Performance ATS Scraper Pipeline")
    parser.add_argument("--domain", default="all",
                        help="ATS source name to run (e.g. 'greenhouse') or 'all' for every source (default: all)")
    parser.add_argument("--query", default="",
                        help="Optional search query tag")
    parser.add_argument("--location", default="",
                        help="Optional location filter")
    parser.add_argument("--limit", type=int, default=0,
                        help="Max companies per source (default: 0 = ALL companies in the CSV)")

    args = parser.parse_args()
    req = _CLI(args)

    print(f"[RUN] Starting pipeline: domain={args.domain!r} limit={args.limit or 'ALL'}")
    asyncio.run(run_scrape_pipeline(req))
