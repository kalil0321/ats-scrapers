"""Global 100-Worker ATS Scraping Pipeline & Orchestration Layer.

Architecture & Flow:
1. FairCompanyProducer: Interleaves companies across all target ATS sources using round-robin distribution,
   pushing CompanyTask objects into a bounded asyncio.Queue (company_queue, maxsize=500). Enforces backpressure.
2. GlobalWorkerPool: Spawns EXACTLY 100 persistent, long-lived asyncio company workers.
   - Workers run continuously, pulling CompanyTask items from company_queue.
   - Each worker owns exactly 1 company at a time.
   - Applies per-ATS AdaptiveConcurrencyController limiter.
   - Invokes scraper (preferring afetch), normalizes jobs, and emits CompanyResult batch to result_queue.
   - Handles errors safely without worker termination.
   - Always calls queue.task_done() and updates sync state.
3. Decoupled DBWriterPool: Spawns 8 dedicated DB workers pulling from bounded result_queue (maxsize=200).
   - Batch persists jobs into PostgreSQL via asyncpg connection pool (or non-blocking executor fallback).
   - Prevents database operations from blocking extraction event loops.
4. PipelineMetrics & Graceful Shutdown: Tracks real-time active workers, peak active companies, latency,
   queue depths, and job/company throughput.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import csv
import dataclasses
import hashlib
import logging
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, AsyncGenerator

# Configure logging
log = logging.getLogger("ats_scrapers.global_pipeline")

try:
    import asyncpg
except ImportError:
    asyncpg = None

try:
    import psycopg2
except ImportError:
    psycopg2 = None

# Ensure src is on sys.path if needed
_ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(_ROOT_DIR / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR / "src"))

# Imports from ats_scrapers package
from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.scrapers import ScraperRegistry, get_scraper
from ats_scrapers.concurrency import AdaptiveConcurrencyController
from ats_scrapers.sync_state import IncrementalSyncState

_COMPANY_ID_CACHE: dict[str, str] = {}
_SEVEN_DAYS_AGO = datetime.now(timezone.utc) - timedelta(days=7)
_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=100, thread_name_prefix="db_executor")


# ─────────────────────────────────────────────────────────────────────────────
# Data Contracts & Data Structures
# ─────────────────────────────────────────────────────────────────────────────

@dataclasses.dataclass
class CompanyTask:
    """Normalized unit of work for one company with full lifecycle instrumentation."""
    source_name: str
    company_name: str
    company_slug: str
    request_id: str
    created_at: float = dataclasses.field(default_factory=time.monotonic)
    queued_at: float = dataclasses.field(default_factory=time.monotonic)
    worker_acquired_at: float | None = None
    load_started_at: float | None = None
    load_completed_at: float | None = None
    dispatch_started_at: float | None = None
    dispatch_completed_at: float | None = None
    fetch_started_at: float | None = None
    fetch_completed_at: float | None = None
    processing_started_at: float | None = None
    save_started_at: float | None = None
    save_completed_at: float | None = None
    completed_at: float | None = None
    worker_id: int = -1
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class CompanyResult:
    """Extraction output batch for one company with lifecycle timestamps."""
    task: CompanyTask
    success: bool
    jobs: list[dict[str, Any]]
    seen_count: int
    accepted_count: int
    rejected_old_count: int
    date_unknown_count: int
    duration_seconds: float
    error_message: str | None = None
    error_type: str | None = None
    worker_id: int = -1
    timestamps: dict[str, float] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class PipelineMetrics:
    """Empirical pipeline performance collector and concurrency instrumentation."""
    start_time: float = dataclasses.field(default_factory=time.monotonic)
    end_time: float = 0.0
    configured_company_workers: int = 100
    active_company_workers: int = 0
    observed_peak_active_companies: int = 0
    
    companies_discovered: int = 0
    companies_queued: int = 0
    companies_completed: int = 0
    companies_failed: int = 0
    
    jobs_extracted: int = 0
    jobs_persisted: int = 0
    jobs_failed: int = 0
    jobs_rejected_old: int = 0
    jobs_date_unknown: int = 0
    
    retry_count: int = 0
    rate_limit_count: int = 0
    timeout_count: int = 0
    
    company_durations: list[float] = dataclasses.field(default_factory=list)
    per_ats_active: dict[str, int] = dataclasses.field(default_factory=dict)
    active_worker_samples: list[int] = dataclasses.field(default_factory=list)
    completed_results: list[CompanyResult] = dataclasses.field(default_factory=list)
    
    _lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)

    async def increment_active_companies(self, source_name: str) -> int:
        async with self._lock:
            self.active_company_workers += 1
            if self.active_company_workers > self.observed_peak_active_companies:
                self.observed_peak_active_companies = self.active_company_workers
            self.per_ats_active[source_name] = self.per_ats_active.get(source_name, 0) + 1
            return self.active_company_workers

    async def decrement_active_companies(self, source_name: str) -> None:
        async with self._lock:
            self.active_company_workers = max(0, self.active_company_workers - 1)
            if source_name in self.per_ats_active:
                self.per_ats_active[source_name] = max(0, self.per_ats_active[source_name] - 1)

    async def record_company_completion(self, result: CompanyResult) -> None:
        async with self._lock:
            self.companies_completed += 1
            if result.success:
                pass
            else:
                self.companies_failed += 1
            
            self.jobs_extracted += result.accepted_count
            self.jobs_rejected_old += result.rejected_old_count
            self.jobs_date_unknown += result.date_unknown_count
            self.company_durations.append(result.duration_seconds)

    async def record_persisted_jobs(self, count: int) -> None:
        async with self._lock:
            self.jobs_persisted += count

    def finish(self) -> None:
        self.end_time = time.monotonic()

    @property
    def total_duration(self) -> float:
        end = self.end_time or time.monotonic()
        return max(0.001, end - self.start_time)

    @property
    def companies_per_second(self) -> float:
        return self.companies_completed / self.total_duration

    @property
    def jobs_per_second(self) -> float:
        return self.jobs_persisted / self.total_duration

    def get_latency_percentiles(self) -> tuple[float, float, float, float]:
        if not self.company_durations:
            return 0.0, 0.0, 0.0, 0.0
        sorted_d = sorted(self.company_durations)
        n = len(sorted_d)
        avg = sum(sorted_d) / n
        p50 = sorted_d[int(n * 0.50)]
        p95 = sorted_d[min(n - 1, int(n * 0.95))]
        p99 = sorted_d[min(n - 1, int(n * 0.99))]
        return avg, p50, p95, p99

    def print_summary(self) -> None:
        dur = self.total_duration
        avg, p50, p95, p99 = self.get_latency_percentiles()
        print("\n" + "=" * 78)
        print("ATS SCRAPER GLOBAL 100-WORKER PIPELINE — EXECUTION REPORT")
        print("=" * 78)
        print(f"  Total Duration               : {dur:.2f} seconds")
        print(f"  Configured Company Workers   : {self.configured_company_workers}")
        print(f"  Observed Peak Active Co's    : {self.observed_peak_active_companies}")
        print(f"  Companies Discovered         : {self.companies_discovered}")
        print(f"  Companies Queued             : {self.companies_queued}")
        print(f"  Companies Processed          : {self.companies_completed} ({self.companies_completed - self.companies_failed} ok, {self.companies_failed} failed)")
        print(f"  Company Throughput           : {self.companies_per_second:.2f} companies / sec")
        print("-" * 78)
        print(f"  Jobs Extracted (<=7d)        : {self.jobs_extracted}")
        print(f"  Jobs Persisted to DB         : {self.jobs_persisted}")
        print(f"  Jobs Rejected (>7d)          : {self.jobs_rejected_old}")
        print(f"  Jobs Date Unknown            : {self.jobs_date_unknown}")
        print(f"  Job Persistence Rate         : {self.jobs_per_second:.2f} jobs / sec")
        print("-" * 78)
        print(f"  Latency (Average)            : {avg:.3f} s")
        print(f"  Latency (p50 / p95 / p99)    : {p50:.3f} s / {p95:.3f} s / {p99:.3f} s")
        print(f"  Rate Limit 429s / Throttles  : {self.rate_limit_count}")
        print("=" * 78 + "\n", flush=True)


# ─────────────────────────────────────────────────────────────────────────────
# Helper Utilities
# ─────────────────────────────────────────────────────────────────────────────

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
    if slug.startswith(("http://", "https://")):
        return slug
    if " " in slug:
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


def is_job_fresh(job_obj: Any) -> tuple[bool, bool]:
    posted = getattr(job_obj, 'posted_at', None) or getattr(job_obj, 'published_at', None) or getattr(job_obj, 'created_at', None)
    if posted is None:
        return True, True
    try:
        if isinstance(posted, str):
            posted = datetime.fromisoformat(posted.replace('Z', '+00:00'))
        if posted.tzinfo is None:
            posted = posted.replace(tzinfo=timezone.utc)
        return posted >= _SEVEN_DAYS_AGO, False
    except Exception:
        return True, True


# ─────────────────────────────────────────────────────────────────────────────
# Fair Streaming Producer
# ─────────────────────────────────────────────────────────────────────────────

class FairCompanyProducer:
    """Streams companies across all ATS providers in round-robin fashion into company_queue.
    
    Prevents single large ATS platforms from monopolizing all 100 worker slots.
    Applies backpressure when company_queue is full (queue size bounded to 500).
    """

    def __init__(
        self,
        target_sources: list[str],
        company_queue: asyncio.Queue[CompanyTask | None],
        max_companies_per_source: int,
        request_id: str,
        sync_state: IncrementalSyncState,
        metrics: PipelineMetrics,
        companies_dir: Path | None = None,
    ) -> None:
        self.target_sources = target_sources
        self.company_queue = company_queue
        self.max_companies_per_source = max_companies_per_source
        self.request_id = request_id
        self.sync_state = sync_state
        self.metrics = metrics
        self.companies_dir = companies_dir or (_ROOT_DIR / "ats-companies")

    async def produce(self, num_workers: int) -> int:
        """Reads CSV files and pushes tasks into queue in round-robin order."""
        source_generators: list[tuple[str, list[tuple[str, str]]]] = []
        total_discovered = 0

        for source in self.target_sources:
            csv_path = self.companies_dir / f"{source}.csv"
            if not csv_path.exists():
                continue
            rows: list[tuple[str, str]] = []
            try:
                with open(csv_path, encoding="utf-8", errors="ignore") as f:
                    for row in csv.DictReader(f):
                        raw_slug = (row.get("slug") or "").strip()
                        raw_url = (row.get("url") or "").strip()
                        name = (row.get("name") or raw_slug or raw_url).strip()
                        if raw_url and (source in ("workday", "avature", "adp", "oracle", "successfactors", "phenom", "taleo", "ukg") or not raw_slug):
                            slug = raw_url
                        elif raw_slug:
                            slug = sanitize_slug(raw_slug)
                        elif raw_url:
                            slug = sanitize_slug(raw_url)
                        else:
                            slug = ""
                        if slug:
                            rows.append((name, slug))
                            if self.max_companies_per_source > 0 and len(rows) >= self.max_companies_per_source:
                                break
            except Exception as e:
                log.error("Error reading CSV for %s: %s", source, e)
            
            if rows:
                source_generators.append((source, rows))
                total_discovered += len(rows)

        self.metrics.companies_discovered = total_discovered

        # Round-Robin Streaming into bounded company_queue
        pointers = [0] * len(source_generators)
        queued_count = 0
        active_sources = len(source_generators)

        while active_sources > 0:
            for idx in range(len(source_generators)):
                source_name, rows = source_generators[idx]
                ptr = pointers[idx]
                if ptr < len(rows):
                    comp_name, comp_slug = rows[ptr]
                    pointers[idx] += 1

                    task = CompanyTask(
                        source_name=source_name,
                        company_name=comp_name,
                        company_slug=comp_slug,
                        request_id=self.request_id,
                    )
                    # Puts item into queue instantaneously (blocks only if queue is full -> Backpressure!)
                    await self.company_queue.put(task)
                    queued_count += 1
                    self.metrics.companies_queued += 1

                    if pointers[idx] == len(rows):
                        active_sources -= 1

        # Send termination sentinels (None) for all workers
        for _ in range(num_workers):
            await self.company_queue.put(None)

        return queued_count


# ─────────────────────────────────────────────────────────────────────────────
# Extraction Execution Helper
# ─────────────────────────────────────────────────────────────────────────────

async def extract_company_jobs(
    task: CompanyTask,
    sem: Any,
    sync_state: IncrementalSyncState,
    worker_id: int = -1,
) -> CompanyResult:
    """Extracts and normalizes jobs for one company using scraper.afetch()."""
    t_start = time.monotonic()
    task.load_started_at = t_start
    task.worker_id = worker_id
    jobs_out: list[dict[str, Any]] = []
    seen = 0
    accepted = 0
    rejected_old = 0
    date_unk = 0
    timestamps: dict[str, float] = {
        "queued_at": task.queued_at,
        "worker_acquired_at": task.worker_acquired_at or t_start,
        "load_started_at": t_start,
    }

    # Incremental Sync Skip Check in parallel worker execution
    if sync_state and sync_state.is_recently_synced(task.source_name, task.company_slug, threshold_minutes=60):
        t_now = time.monotonic()
        task.load_completed_at = t_now
        task.completed_at = t_now
        timestamps["load_completed_at"] = t_now
        timestamps["completed_at"] = t_now
        return CompanyResult(
            task=task,
            success=True,
            jobs=[],
            seen_count=0,
            accepted_count=0,
            rejected_old_count=0,
            date_unknown_count=0,
            duration_seconds=t_now - t_start,
            worker_id=worker_id,
            timestamps=timestamps,
        )

    if not (ScraperRegistry and ScraperRegistry.has_scraper(task.source_name)):
        t_now = time.monotonic()
        task.load_completed_at = t_now
        task.completed_at = t_now
        timestamps["load_completed_at"] = t_now
        timestamps["completed_at"] = t_now
        return CompanyResult(
            task=task,
            success=True,
            jobs=[],
            seen_count=0,
            accepted_count=0,
            rejected_old_count=0,
            date_unknown_count=0,
            duration_seconds=t_now - t_start,
            worker_id=worker_id,
            timestamps=timestamps,
        )

    try:
        task.load_completed_at = time.monotonic()
        timestamps["load_completed_at"] = task.load_completed_at

        task.dispatch_started_at = time.monotonic()
        try:
            scraper = get_scraper(task.source_name, task.company_slug, company_name=task.company_name, include_descriptions=False)
        except TypeError:
            try:
                scraper = get_scraper(task.source_name, task.company_slug, company_name=task.company_name)
            except TypeError:
                scraper = get_scraper(task.source_name, task.company_slug)
        raw_jobs = None
        task.dispatch_completed_at = time.monotonic()
        timestamps["dispatch_started_at"] = task.dispatch_started_at
        timestamps["dispatch_completed_at"] = task.dispatch_completed_at

        task.fetch_started_at = time.monotonic()
        timestamps["fetch_started_at"] = task.fetch_started_at

        if hasattr(scraper, "afetch"):
            try:
                async with sem:
                    raw_jobs = await scraper.afetch()
                if sem and hasattr(sem, "report_success"):
                    sem.report_success()
            except CompanyNotFoundError:
                raw_jobs = []
            except Exception as exc:
                err_str = str(exc)
                if "not found" in err_str.lower() or "404" in err_str:
                    raw_jobs = []
                else:
                    if "429" in err_str and sem and hasattr(sem, "report_429"):
                        sem.report_429()
                    elif "timeout" in err_str.lower() and sem and hasattr(sem, "report_timeout"):
                        sem.report_timeout()
                    raise exc
        else:
            loop = asyncio.get_running_loop()
            try:
                raw_jobs = await loop.run_in_executor(_EXECUTOR, scraper.fetch)
            except CompanyNotFoundError:
                raw_jobs = []

        task.fetch_completed_at = time.monotonic()
        timestamps["fetch_completed_at"] = task.fetch_completed_at

        task.processing_started_at = time.monotonic()
        timestamps["processing_started_at"] = task.processing_started_at

        fresh_ats_ids: list[str] = []
        accepted_items: list[tuple[Any, bool]] = []
        for j in (raw_jobs or []):
            seen += 1
            title = str(getattr(j, 'title', '') or '').strip()
            if not title:
                continue

            fresh, is_unk = is_job_fresh(j)
            if not fresh:
                rejected_old += 1
                continue

            accepted += 1
            if is_unk:
                date_unk += 1

            ats_id_val = str(getattr(j, 'ats_id', '') or getattr(j, 'global_id', '') or f"{task.company_slug}-{uuid.uuid4().hex[:6]}")
            fresh_ats_ids.append(ats_id_val)
            accepted_items.append((j, is_unk))

        # Bounded description enrichment
        enrich_sem = asyncio.Semaphore(5)
        async def _enrich_one(job_obj: Any, idx: int) -> str:
            desc = str(getattr(job_obj, 'description', '') or '').strip()
            if len(desc) >= 80:
                return desc
            try:
                async with enrich_sem:
                    if hasattr(scraper, "aget_description"):
                        enriched = await asyncio.wait_for(scraper.aget_description(job_obj), timeout=5.0)
                    elif hasattr(scraper, "get_description"):
                        loop = asyncio.get_running_loop()
                        enriched = await asyncio.wait_for(
                            loop.run_in_executor(_EXECUTOR, scraper.get_description, job_obj),
                            timeout=5.0
                        )
                    else:
                        enriched = None
                if enriched and len(enriched.strip()) > 80:
                    return enriched.strip()
            except Exception:
                pass
            return desc or str(getattr(job_obj, 'title', '') or '').strip()

        if accepted_items:
            enriched_descs = await asyncio.gather(*(_enrich_one(j, i) for i, (j, _) in enumerate(accepted_items)))
        else:
            enriched_descs = []

        for (j, is_unk), desc_text in zip(accepted_items, enriched_descs):
            title = str(getattr(j, 'title', '') or '').strip()
            apply_url = str(getattr(j, 'apply_url', '') or getattr(j, 'url', '') or f"https://jobs.{task.company_slug}.com")
            if not desc_text:
                desc_text = title

            desc_html = ""
            if hasattr(j, 'raw') and isinstance(j.raw, dict):
                desc_html = str(j.raw.get("description_html") or "")
            if not desc_html:
                desc_html = getattr(j, 'description_html', None) or desc_text

            posted_dt = getattr(j, 'posted_at', None) or getattr(j, 'published_at', None) or getattr(j, 'created_at', None)
            
            uuid_re = re.compile(r'^[0-9a-fA-F-]{20,}$')
            raw_comp = str(getattr(j, 'company', '') or '').strip()
            if not raw_comp or uuid_re.match(raw_comp) or raw_comp.startswith('http'):
                co_name = task.company_name or task.company_slug.capitalize()
            else:
                co_name = raw_comp or task.company_name or task.company_slug.capitalize()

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
            is_ats_slug = task.company_slug.startswith('http') or any(ats in task.company_slug.lower() for ats in [
                'adp.com', 'workday', 'greenhouse', 'lever', 'taleo', 'oracle', 'avature',
                'successfactors', 'phenom', 'ukg', 'smartrecruiters', 'icims'
            ])
            if is_ats_slug or not task.company_slug:
                clean_c = re.sub(r'[^a-zA-Z0-9]', '', co_name).lower()
                clean_slug = clean_c or "employer"
                co_domain = f"{clean_slug}.com"
            else:
                clean_slug = re.sub(r'[^a-zA-Z0-9]', '', task.company_slug).lower()
                co_domain = f"{clean_slug}.com"

            co_logo = f"https://www.google.com/s2/favicons?domain={co_domain}&sz=128" if co_domain else None

            jobs_out.append({
                'title': title,
                'slug': f"{clean_slug}-{uuid.uuid4().hex[:6]}",
                'company_name': co_name,
                'company_slug': clean_slug,
                'company_domain': co_domain,
                'company_logo_url': co_logo,
                'description': desc_text[:25000],
                'description_html': desc_html[:50000],
                'apply_url': apply_url,
                'location_city': loc_city,
                'location_country': country,
                'location_display': loc_disp,
                'work_type': work_type,
                'employment_type': 'full_time',
                'seniority_level': 'mid',
                'category': auto_category(title),
                'ats_provider': task.source_name,
                'ats_job_id': ats_id_val,
                'posted_at': posted_dt,
            })

        if sync_state and fresh_ats_ids:
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(_EXECUTOR, sync_state.record_sync, task.source_name, task.company_slug, fresh_ats_ids)
            except Exception:
                sync_state.record_sync(task.source_name, task.company_slug, fresh_ats_ids)

        t_end = time.monotonic()
        task.completed_at = t_end
        timestamps["completed_at"] = t_end
        duration = t_end - t_start

        return CompanyResult(
            task=task,
            success=True,
            jobs=jobs_out,
            seen_count=seen,
            accepted_count=accepted,
            rejected_old_count=rejected_old,
            date_unknown_count=date_unk,
            duration_seconds=duration,
            worker_id=worker_id,
            timestamps=timestamps,
        )

    except Exception as exc:
        t_end = time.monotonic()
        task.completed_at = t_end
        timestamps["completed_at"] = t_end
        duration = t_end - t_start
        return CompanyResult(
            task=task,
            success=False,
            jobs=[],
            seen_count=0,
            accepted_count=0,
            rejected_old_count=0,
            date_unknown_count=0,
            duration_seconds=duration,
            error_message=str(exc),
            error_type=type(exc).__name__,
            worker_id=worker_id,
            timestamps=timestamps,
        )


# ─────────────────────────────────────────────────────────────────────────────
# Decoupled Database Writer Pool
# ─────────────────────────────────────────────────────────────────────────────

def _save_jobs_sync_psycopg2(db_url: str, jobs: list[dict], request_id: str) -> int:
    if not jobs or not psycopg2:
        return 0
    saved = 0
    try:
        conn = psycopg2.connect(db_url, connect_timeout=1)
        with conn.cursor() as cur:
            for job in jobs:
                clean_slug = re.sub(r'[^a-z0-9\-]', '', job['company_slug'].lower()) or "company"
                cur.execute("SELECT id FROM companies WHERE slug = %s;", (clean_slug,))
                row = cur.fetchone()
                if row:
                    cid = str(row[0])
                else:
                    cur.execute("""
                        INSERT INTO companies (id, name, slug, domain, is_active, created_at, updated_at)
                        VALUES (gen_random_uuid(), %s, %s, %s, TRUE, NOW(), NOW())
                        ON CONFLICT (slug) DO UPDATE SET updated_at = NOW()
                        RETURNING id;
                    """, (job['company_name'], clean_slug, job['company_domain']))
                    cid = str(cur.fetchone()[0])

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
                        %s, 'active', 'ats',
                        %s::uuid,
                        NOW(), %s, NOW(), NOW(),
                        NOW(), NOW()
                    )
                    ON CONFLICT (dedup_hash) DO UPDATE SET
                        scrape_request_id = EXCLUDED.scrape_request_id,
                        description       = CASE WHEN LENGTH(EXCLUDED.description) > LENGTH(jobs.description) THEN EXCLUDED.description ELSE jobs.description END,
                        location_city     = COALESCE(EXCLUDED.location_city, jobs.location_city),
                        location_country  = COALESCE(EXCLUDED.location_country, jobs.location_country),
                        location_display  = COALESCE(EXCLUDED.location_display, jobs.location_display),
                        apply_url         = COALESCE(EXCLUDED.apply_url, jobs.apply_url),
                        company_name      = COALESCE(EXCLUDED.company_name, jobs.company_name),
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
                    dedup,
                    request_id,
                    pub_at,
                ))
                saved += 1
        conn.commit()
        conn.close()
    except Exception as e:
        log.error("Sync DB error: %s", e)
    return saved


class DBWriterPool:
    """Decoupled Database Ingestion Pool consuming CompanyResult items from result_queue.
    
    Supports asyncpg connection pool for maximum asynchronous throughput,
    with an executor-based psycopg2 fallback when asyncpg connection parameters differ.
    """

    def __init__(
        self,
        db_url: str,
        result_queue: asyncio.Queue[CompanyResult | None],
        metrics: PipelineMetrics,
        num_db_workers: int = 8,
    ) -> None:
        self.db_url = db_url
        self.result_queue = result_queue
        self.metrics = metrics
        self.num_db_workers = num_db_workers
        self.pool: Any = None
        self.db_available: bool = True
        self._workers: list[asyncio.Task] = []

    async def initialize(self) -> None:
        if asyncpg and self.db_url and self.db_url.startswith("postgres"):
            try:
                self.pool = await asyncio.wait_for(
                    asyncpg.create_pool(self.db_url, min_size=2, max_size=self.num_db_workers * 2, command_timeout=1.0),
                    timeout=1.0
                )
            except Exception as e:
                self.pool = None

        if self.pool is None and psycopg2 and self.db_url:
            loop = asyncio.get_running_loop()
            def _probe():
                try:
                    c = psycopg2.connect(self.db_url, connect_timeout=1)
                    c.close()
                    return True
                except Exception:
                    return False
            self.db_available = await loop.run_in_executor(_EXECUTOR, _probe)

    async def start(self) -> None:
        await self.initialize()
        for worker_id in range(self.num_db_workers):
            task = asyncio.create_task(
                self._db_worker_loop(worker_id),
                name=f"db_worker_{worker_id}"
            )
            self._workers.append(task)

    async def _db_worker_loop(self, worker_id: int) -> None:
        while True:
            result = await self.result_queue.get()
            if result is None:
                self.result_queue.task_done()
                break

            if result.jobs and self.db_available:
                saved = 0
                t_save_start = time.monotonic()
                if self.pool:
                    saved = await self._save_jobs_asyncpg(result.jobs, result.task.request_id)
                else:
                    loop = asyncio.get_running_loop()
                    saved = await loop.run_in_executor(
                        _EXECUTOR, _save_jobs_sync_psycopg2, self.db_url, result.jobs, result.task.request_id
                    )
                t_save_end = time.monotonic()
                result.task.save_started_at = t_save_start
                result.task.save_completed_at = t_save_end
                result.timestamps["save_started_at"] = t_save_start
                result.timestamps["save_completed_at"] = t_save_end
                await self.metrics.record_persisted_jobs(saved)

            self.result_queue.task_done()

    async def _save_jobs_asyncpg(self, jobs: list[dict], request_id: str) -> int:
        if not jobs or not self.pool:
            return 0
        saved = 0
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    for job in jobs:
                        clean_slug = re.sub(r'[^a-z0-9\-]', '', job['company_slug'].lower()) or "company"
                        cid_row = await conn.fetchrow("""
                            INSERT INTO companies (id, name, slug, domain, is_active, created_at, updated_at)
                            VALUES (gen_random_uuid(), $1, $2, $3, TRUE, NOW(), NOW())
                            ON CONFLICT (slug) DO UPDATE SET updated_at = NOW()
                            RETURNING id;
                        """, job['company_name'], clean_slug, job['company_domain'])
                        if not cid_row:
                            cid_row = await conn.fetchrow("SELECT id FROM companies WHERE slug = $1;", clean_slug)
                        cid = str(cid_row['id']) if cid_row else str(uuid.uuid4())

                        dedup = compute_dedup_hash(
                            job['title'], job['company_name'],
                            job['location_country'], job['employment_type']
                        )
                        slug = job['slug'][:200]
                        raw_pub = job.get('posted_at')
                        if isinstance(raw_pub, datetime):
                            pub_at = raw_pub if raw_pub.tzinfo is not None else raw_pub.replace(tzinfo=timezone.utc)
                        elif isinstance(raw_pub, str) and raw_pub.strip():
                            try:
                                parsed_pub = datetime.fromisoformat(raw_pub.replace('Z', '+00:00'))
                                pub_at = parsed_pub if parsed_pub.tzinfo is not None else parsed_pub.replace(tzinfo=timezone.utc)
                            except Exception:
                                pub_at = datetime.now(timezone.utc)
                        else:
                            pub_at = datetime.now(timezone.utc)
                        await conn.execute("""
                            INSERT INTO jobs (
                                id, company_id,
                                title, slug, description, description_html,
                                work_type, employment_type, experience_level,
                                location_city, location_country, location_display,
                                apply_url, ats_apply_url,
                                company_name, company_domain, company_logo_url, category,
                                source_ats, ats_provider, ats_job_id,
                                dedup_hash, status, source,
                                scrape_request_id,
                                scraped_at, published_at, first_seen_at, last_seen_at,
                                created_at, updated_at
                            ) VALUES (
                                gen_random_uuid(), $1::uuid,
                                $2, $3, $4, $5,
                                $6, $7, $8,
                                $9, $10, $11,
                                $12, $13,
                                $14, $15, $16, $17,
                                $18, $19, $20,
                                $21, 'active', 'ats',
                                $22::uuid,
                                NOW(), $23, NOW(), NOW(),
                                NOW(), NOW()
                            )
                            ON CONFLICT (dedup_hash) DO UPDATE SET
                                scrape_request_id = EXCLUDED.scrape_request_id,
                                description       = CASE WHEN LENGTH(EXCLUDED.description) > LENGTH(jobs.description) THEN EXCLUDED.description ELSE jobs.description END,
                                location_city     = COALESCE(EXCLUDED.location_city, jobs.location_city),
                                location_country  = COALESCE(EXCLUDED.location_country, jobs.location_country),
                                location_display  = COALESCE(EXCLUDED.location_display, jobs.location_display),
                                apply_url         = COALESCE(EXCLUDED.apply_url, jobs.apply_url),
                                company_name      = COALESCE(EXCLUDED.company_name, jobs.company_name),
                                scraped_at        = NOW(),
                                last_seen_at      = NOW(),
                                updated_at        = NOW(),
                                status            = 'active';
                        """,
                            cid,
                            job['title'], slug, job['description'], job['description_html'],
                            job['work_type'], job['employment_type'], job.get('seniority_level', 'mid'),
                            job.get('location_city'), job['location_country'], job['location_display'],
                            job['apply_url'], job['apply_url'],
                            job['company_name'], job['company_domain'], job.get('company_logo_url'), job['category'],
                            job.get('ats_provider', ''), job.get('ats_provider', ''), job.get('ats_job_id', ''),
                            dedup,
                            request_id,
                            pub_at,
                        )
                        saved += 1
        except Exception as e:
            log.error("Asyncpg DB error: %s (%s)", type(e).__name__, e)
        return saved

    async def close(self) -> None:
        # Push sentinels (None) to terminate all DB workers
        for _ in range(self.num_db_workers):
            await self.result_queue.put(None)
        await asyncio.gather(*self._workers, return_exceptions=True)
        if self.pool:
            await self.pool.close()


# ─────────────────────────────────────────────────────────────────────────────
# Global Persistent 100-Worker Pool
# ─────────────────────────────────────────────────────────────────────────────

class GlobalCompanyWorkerPool:
    """Manages EXACTLY 100 persistent company worker tasks shared across all ATS sources."""

    def __init__(
        self,
        company_queue: asyncio.Queue[CompanyTask | None],
        result_queue: asyncio.Queue[CompanyResult | None],
        sync_state: IncrementalSyncState,
        metrics: PipelineMetrics,
        num_workers: int = 100,
        verbose: bool = True,
    ) -> None:
        self.company_queue = company_queue
        self.result_queue = result_queue
        self.sync_state = sync_state
        self.metrics = metrics
        self.num_workers = num_workers
        self.verbose = verbose
        self.workers: list[asyncio.Task] = []
        self.worker_ids_processed: dict[int, int] = {}
        self.started_count = 0
        self.completed_count = 0
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        self.metrics.configured_company_workers = self.num_workers
        for worker_id in range(self.num_workers):
            task = asyncio.create_task(
                self._company_worker_loop(worker_id),
                name=f"global_company_worker_{worker_id}"
            )
            self.workers.append(task)

    async def _company_worker_loop(self, worker_id: int) -> None:
        w_id = worker_id + 1
        while True:
            task = await self.company_queue.get()
            if task is None:
                self.company_queue.task_done()
                break

            t_acquired = time.monotonic()
            task.worker_acquired_at = t_acquired
            task.worker_id = w_id

            prefix = task.source_name[:3].upper()
            clean_co_name = task.company_name.encode('ascii', 'ignore').decode('ascii')[:28] or task.company_slug[:28]

            # Atomic counter update ONLY - lock is released immediately!
            async with self._lock:
                self.started_count += 1
                started = self.started_count
                self.worker_ids_processed[worker_id] = self.worker_ids_processed.get(worker_id, 0) + 1

            total_co = self.metrics.companies_discovered or 1

            # PRINT OUTSIDE LOCK: All workers print concurrently without waiting on each other!
            if self.verbose:
                print(f"  [W{w_id:03d}|{prefix}] -> START: {clean_co_name} ({started}/{total_co})", flush=True)

            # Track active company concurrency
            await self.metrics.increment_active_companies(task.source_name)
            sem = AdaptiveConcurrencyController.get_semaphore(task.source_name)
            result: CompanyResult | None = None
            
            try:
                try:
                    result = await extract_company_jobs(task, sem, self.sync_state, worker_id=w_id)
                except TypeError as te:
                    if "worker_id" in str(te):
                        result = await extract_company_jobs(task, sem, self.sync_state)
                    else:
                        raise
                result.worker_id = w_id

                # Push company result batch into bounded result_queue
                await self.result_queue.put(result)
                await self.metrics.record_company_completion(result)

            except Exception as exc:
                log.error("Unhandled error in worker %d processing %s/%s: %s", w_id, task.source_name, task.company_slug, exc)
                t_err = time.monotonic()
                err_result = CompanyResult(
                    task=task,
                    success=False,
                    jobs=[],
                    seen_count=0,
                    accepted_count=0,
                    rejected_old_count=0,
                    date_unknown_count=0,
                    duration_seconds=t_err - t_acquired,
                    error_message=str(exc),
                    error_type=type(exc).__name__,
                    worker_id=w_id,
                    timestamps={"queued_at": task.queued_at, "worker_acquired_at": t_acquired, "completed_at": t_err},
                )
                await self.result_queue.put(err_result)
                await self.metrics.record_company_completion(err_result)
                result = err_result

            finally:
                await self.metrics.decrement_active_companies(task.source_name)
                
                # Atomic completed counter update ONLY
                async with self._lock:
                    self.completed_count += 1
                    curr = self.completed_count

                active = sem.active_tasks if hasattr(sem, 'active_tasks') else 1
                max_act = sem.max_active_tasks if hasattr(sem, 'max_active_tasks') else 1
                
                # PRINT OUTSIDE LOCK: Workers print completions concurrently
                if self.verbose and result is not None:
                    status_str = f"{result.accepted_count} fresh / {result.seen_count} seen" if result.success else f"FAILED: {result.error_type}"
                    print(f"  [W{w_id:03d}|{prefix} DONE {curr:04d}/{total_co:04d}] active={active} max={max_act} | {clean_co_name:<28} -> {status_str}", flush=True)

                self.company_queue.task_done()

    async def wait_completion(self) -> None:
        # Wait for all company_queue tasks to be processed
        await self.company_queue.join()
        # Ensure all worker tasks gracefully exit after consuming sentinels
        await asyncio.gather(*self.workers, return_exceptions=True)


# ─────────────────────────────────────────────────────────────────────────────
# Pipeline Orchestrator Entrypoint
# ─────────────────────────────────────────────────────────────────────────────

async def run_global_pipeline(
    target_sources: list[str],
    max_companies_per_source: int = 0,
    num_company_workers: int = 100,
    num_db_workers: int = 8,
    company_queue_size: int = 500,
    result_queue_size: int = 200,
    db_url: str | None = None,
    request_id: str | None = None,
) -> PipelineMetrics:
    """Main Orchestrator executing the Global 100-Worker Architecture."""
    req_id = request_id or str(uuid.uuid4())
    database_url = db_url or os.environ.get("WORKSPHERE_DB_URL", "postgresql://postgres:postgres@localhost:5432/worksphere")

    metrics = PipelineMetrics(configured_company_workers=num_company_workers)
    sync_state = IncrementalSyncState(db_url=database_url)

    company_queue: asyncio.Queue[CompanyTask | None] = asyncio.Queue(maxsize=company_queue_size)
    result_queue: asyncio.Queue[CompanyResult | None] = asyncio.Queue(maxsize=result_queue_size)

    log.info("Starting Global Pipeline (Workers=%d, Sources=%d)", num_company_workers, len(target_sources))

    # Initialize Decoupled Database Writer Pool
    db_pool = DBWriterPool(
        db_url=database_url,
        result_queue=result_queue,
        metrics=metrics,
        num_db_workers=num_db_workers,
    )
    await db_pool.start()

    # Initialize Global Company Worker Pool (EXACTLY 100 persistent workers)
    worker_pool = GlobalCompanyWorkerPool(
        company_queue=company_queue,
        result_queue=result_queue,
        sync_state=sync_state,
        metrics=metrics,
        num_workers=num_company_workers,
    )
    await worker_pool.start()

    # Initialize Fair Streaming Producer
    producer = FairCompanyProducer(
        target_sources=target_sources,
        company_queue=company_queue,
        max_companies_per_source=max_companies_per_source,
        request_id=req_id,
        sync_state=sync_state,
        metrics=metrics,
    )

    # Stream companies into company_queue
    producer_task = asyncio.create_task(producer.produce(num_company_workers))

    # Wait for producer and company workers to finish
    await producer_task
    await worker_pool.wait_completion()

    # Wait for result_queue to drain and close database pool
    await result_queue.join()
    await db_pool.close()

    metrics.finish()
    return metrics
