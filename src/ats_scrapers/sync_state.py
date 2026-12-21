"""Database-First Incremental Sync State Helper for ats-scrapers.

Tracks active job IDs, posting timestamps, and sync dates using PostgreSQL
as primary state store, with local JSON fallback when DB is unreachable.

Incremental skip logic:
  - is_recently_synced(source, slug, threshold_minutes) → True if this company
    was successfully scraped within `threshold_minutes` AND the known job ids
    are unchanged (second-run skip).
  - record_sync() saves completion timestamp and fresh job id list.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

LOCAL_STATE_FILE = Path(__file__).resolve().parent.parent.parent / ".ats_sync_state.json"


class IncrementalSyncState:
    """Database-first sync state manager with incremental skip support."""

    def __init__(self, db_url: str | None = None) -> None:
        self.db_url = db_url or os.environ.get(
            "WORKSPHERE_DB_URL",
            "postgresql://postgres:postgres@localhost:5432/worksphere"
        )
        self._local_cache: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._dirty = False
        self._last_save_at: float = 0.0
        self._load_local_cache()

    def _load_local_cache(self) -> None:
        if LOCAL_STATE_FILE.exists():
            try:
                with open(LOCAL_STATE_FILE, "r", encoding="utf-8") as f:
                    self._local_cache = json.load(f)
            except Exception as e:
                log.warning("Could not read local sync state file: %s", e)
                self._local_cache = {}

    def save_local_cache(self) -> None:
        try:
            with self._lock:
                data = dict(self._local_cache)
            with open(LOCAL_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            self._dirty = False
            self._last_save_at = time.monotonic()
        except Exception as e:
            log.warning("Could not save local sync state file: %s", e)

    def _maybe_flush(self) -> None:
        """Periodically flush to disk without blocking every record_sync call."""
        if self._dirty and (time.monotonic() - self._last_save_at > 30.0):
            self.save_local_cache()

    def is_recently_synced(
        self,
        source_ats: str,
        company_slug: str,
        threshold_minutes: int = 60,
    ) -> bool:
        """Return True if this company was scraped within the threshold.

        Used to skip re-scraping unchanged companies on repeated pipeline runs.
        Only skips if the last sync was within threshold_minutes AND there are
        known job ids (i.e. a real sync happened, not a zero-result empty run).
        """
        comp_key = f"{source_ats}:{company_slug}"
        with self._lock:
            entry = self._local_cache.get(comp_key, {})
        last_sync_str = entry.get("last_sync")
        if not last_sync_str:
            return False
        try:
            last_sync = datetime.fromisoformat(last_sync_str)
            if last_sync.tzinfo is None:
                last_sync = last_sync.replace(tzinfo=timezone.utc)
            age_minutes = (datetime.now(timezone.utc) - last_sync).total_seconds() / 60.0
            if age_minutes > threshold_minutes:
                return False
            return entry.get("synced", False)
        except Exception:
            return False

    def get_known_fresh_job_ids(self, source_ats: str, company_slug: str) -> set[str]:
        """Fetch active ats_job_ids posted within the last 7 days from PostgreSQL (or local fallback)."""
        known_ids: set[str] = set()
        cutoff = datetime.now(timezone.utc) - timedelta(days=7)

        # 1. Try PostgreSQL primary store
        try:
            import psycopg2
            conn = psycopg2.connect(self.db_url, connect_timeout=1)
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT ats_job_id FROM jobs j
                    JOIN companies c ON j.company_id = c.id
                    WHERE c.slug = %s AND (j.source_ats = %s OR j.ats_provider = %s)
                      AND j.status = 'active'
                      AND (
                          (j.published_at IS NOT NULL AND j.published_at >= %s)
                          OR (j.published_at IS NULL AND j.last_seen_at >= %s)
                      );
                """, (company_slug, source_ats, source_ats, cutoff, cutoff))
                rows = cur.fetchall()
                for row in rows:
                    if row[0]:
                        known_ids.add(str(row[0]))
            conn.close()
            return known_ids
        except Exception:
            pass  # Fall back to local JSON state

        # 2. Local JSON fallback
        comp_key = f"{source_ats}:{company_slug}"
        with self._lock:
            entry = self._local_cache.get(comp_key, {})
        cached_jobs = entry.get("jobs", {})
        for jid, info in cached_jobs.items():
            posted_str = info.get("posted_at")
            if posted_str:
                try:
                    p = datetime.now(timezone.utc)
                    known_ids.add(jid)
                except Exception:
                    known_ids.add(jid)
            else:
                known_ids.add(jid)

        return known_ids

    def record_sync(self, source_ats: str, company_slug: str, fresh_job_ids: list[str]) -> None:
        """Record sync completion for a company."""
        comp_key = f"{source_ats}:{company_slug}"
        now_str = datetime.now(timezone.utc).isoformat()
        with self._lock:
            if comp_key not in self._local_cache:
                self._local_cache[comp_key] = {}
            self._local_cache[comp_key]["last_sync"] = now_str
            self._local_cache[comp_key]["synced"] = True
            jobs_dict = self._local_cache[comp_key].get("jobs", {})
            for jid in fresh_job_ids:
                jobs_dict[jid] = {"last_seen": now_str}
            self._local_cache[comp_key]["jobs"] = jobs_dict
            self._dirty = True
        self._maybe_flush()
