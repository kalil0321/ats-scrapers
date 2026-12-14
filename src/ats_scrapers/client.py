"""Layer 1: dataset client.

Reads the published Cloudflare-hosted snapshot and returns a pandas DataFrame.
This is the path almost every user will take — `from ats_scrapers import search`.

Implementation notes:
- Caches manifest + downloaded snapshot in memory for the process lifetime.
- Filters happen client-side on the loaded DataFrame. Per-source slices are
  relatively small; the full cross-source snapshot is multi-gigabyte.
- For large-scale or real-time use, swap `Client` for the per-ATS scrapers.
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.util import find_spec
from io import BytesIO
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx
import numpy as np
import pandas as pd

from ats_scrapers.exceptions import StorageError
from ats_scrapers.identity import TENANT_SCOPED_ATS, compose_global_id
from ats_scrapers.manifest import DEFAULT_MANIFEST_URL, USER_AGENT, Manifest
from ats_scrapers.models import ATSType, normalize_compensation_period

if TYPE_CHECKING:
    from collections.abc import Iterable


class Client:
    """Read-side client for the public ats-scrapers dataset.

    >>> client = Client()
    >>> df = client.search(query="rust", remote=True, ats="greenhouse")

    Pass a custom `manifest_url` to point at a fork or staging environment.
    """

    def __init__(
        self,
        *,
        manifest_url: str = DEFAULT_MANIFEST_URL,
        prefer_parquet: bool | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._manifest_url = manifest_url
        self._prefer_parquet = _has_parquet_engine() if prefer_parquet is None else prefer_parquet
        self._http_client = http_client or httpx.Client(
            timeout=120.0, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        self._owns_http = http_client is None
        self._manifest: Manifest | None = None
        self._snapshot: pd.DataFrame | None = None
        self._companies: pd.DataFrame | None = None

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_http:
            self._http_client.close()

    @property
    def manifest(self) -> Manifest:
        if self._manifest is None:
            self._manifest = Manifest.fetch(self._manifest_url, client=self._http_client)
        return self._manifest

    def load(
        self,
        *,
        ats: ATSType | str | None = None,
        date: str | None = None,
    ) -> pd.DataFrame:
        """Load a slice of the dataset as a DataFrame.

        Without arguments, loads the full snapshot. `ats` loads one ATS slice
        (much smaller). `date` loads a single day's delta.
        """
        if ats is not None and date is not None:
            raise ValueError("Pass either `ats` or `date`, not both")

        if ats is not None:
            url = self.manifest.url_for_ats(ats, prefer_parquet=self._prefer_parquet)
            return _normalize_dataset(self._download(url))

        if date is not None:
            url = self.manifest.url_for_date(date, prefer_parquet=self._prefer_parquet)
            return _normalize_dataset(self._download(url))

        if self._snapshot is None:
            url = self.manifest.url_for_all(prefer_parquet=self._prefer_parquet)
            self._snapshot = _normalize_dataset(self._download(url))
        return self._snapshot

    def companies(self) -> pd.DataFrame:
        """Load the companies directory (``ats``, ``name``, ``slug``, ``url``, ``options``).

        One row per tracked tenant. Cached in memory for the client's
        lifetime — it's a few MB, far smaller than any jobs slice.
        """
        if self._companies is None:
            url = self.manifest.url_for_companies(prefer_parquet=self._prefer_parquet)
            self._companies = self._download(url)
        return self._companies

    def find_company(self, name: str, *, limit: int = 10) -> pd.DataFrame:
        """Find tracked companies by (partial) name or slug.

        Case-insensitive literal substring match — the answer to
        "which ATS is this company on?" without knowing any ATS
        exists:

        >>> Client().find_company("openai")
             ats    name  slug  url
        0  ashby  OpenAI  openai  https://jobs.ashbyhq.com/openai

        Rows whose slug matches exactly sort first, then exact name
        matches, then everything else. Pass a row to
        :func:`~ats_scrapers.scraper_for` to scrape it.
        """
        df = self.companies()
        needle = name.strip().lower()
        if not needle:
            return df.head(0)
        names = df["name"].fillna("").str.lower()
        slugs = df["slug"].fillna("").astype(str).str.lower()
        matches = df[
            names.str.contains(needle, regex=False) | slugs.str.contains(needle, regex=False)
        ].copy()
        rank = (slugs.loc[matches.index] != needle).astype(int) * 2 + (
            names.loc[matches.index] != needle
        ).astype(int)
        matches = matches.loc[rank.sort_values(kind="stable").index]
        return matches.head(limit).reset_index(drop=True)

    def search(
        self,
        query: str | None = None,
        *,
        location: str | None = None,
        company: str | None = None,
        ats: ATSType | str | None = None,
        remote: bool | None = None,
        salary_min: float | None = None,
        salary_max: float | None = None,
        experience_max: int | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """Filter the snapshot by common criteria.

        All string filters are case-insensitive substring matches. Salary
        filters compare against `salary_min`/`salary_max` columns when present.
        """
        df = self.load(ats=ats)

        # regex=False everywhere: the documented contract is literal
        # substring matching, and regex mode on user input is both a
        # ReDoS vector (catastrophic backtracking) and a correctness
        # bug — search("c++") would die on an invalid pattern.
        if query:
            df = df[df["title"].str.contains(query, case=False, na=False, regex=False)]
        if location:
            df = df[
                df["location"].fillna("").str.contains(
                    location, case=False, na=False, regex=False
                )
            ]
        if company:
            df = df[df["company"].str.contains(company, case=False, na=False, regex=False)]
        if remote is not None:
            location_remote = (
                df["location"]
                .fillna("")
                .str.contains("remote", case=False, na=False, regex=False)
                if "location" in df.columns
                else pd.Series(False, index=df.index)
            )
            if "is_remote" in df.columns:
                known_remote = df["is_remote"].eq(remote).fillna(False)
                if remote:
                    # Fall back to the location text only when the structured
                    # flag is unknown; an explicit False remains authoritative.
                    unknown_remote = df["is_remote"].isna() & location_remote
                    df = df[known_remote | unknown_remote]
                else:
                    df = df[known_remote]
            elif remote:
                df = df[location_remote]
            else:
                df = df[~location_remote]
        if salary_min is not None and "salary_max" in df.columns:
            df = df[df["salary_max"].fillna(0) >= salary_min]
        if salary_max is not None and "salary_min" in df.columns:
            df = df[df["salary_min"].fillna(float("inf")) <= salary_max]
        if experience_max is not None and "experience" in df.columns:
            df = df[df["experience"].fillna(0) <= experience_max]

        if limit is not None:
            df = df.head(limit)
        return df.reset_index(drop=True)

    def _download(self, url: str) -> pd.DataFrame:
        try:
            response = self._http_client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise StorageError(f"Failed to download {url}: {exc}") from exc

        buffer = BytesIO(response.content)
        if url.endswith(".parquet"):
            try:
                return pd.read_parquet(buffer)
            except ImportError as exc:
                raise StorageError(
                    "This dataset artifact is Parquet-only, but no Parquet engine "
                    "is installed. Install with `pip install ats-scrapers[parquet]`, "
                    "or load a per-ATS CSV slice with `Client(prefer_parquet=False).load(ats=...)`."
                ) from exc
        return pd.read_csv(buffer, dtype={"job_category": "string"})


@lru_cache(maxsize=1)
def _default_client() -> Client:
    return Client()


def _has_parquet_engine() -> bool:
    return find_spec("pyarrow") is not None or find_spec("fastparquet") is not None


def _nested_cell(value: object) -> object:
    if isinstance(value, str):
        return json.loads(value)
    return _native_nested(value)


def _native_nested(value: object) -> object:
    if isinstance(value, np.ndarray):
        value = value.tolist()
    if isinstance(value, list):
        return [_native_nested(item) for item in value]
    if isinstance(value, dict):
        return {key: _native_nested(item) for key, item in value.items()}
    return value


def _workload_cell(value: object) -> object:
    value = _nested_cell(value)
    if isinstance(value, list):
        return {"values": value} if value else None
    if isinstance(value, dict):
        return {key: item for key, item in value.items() if item is not None}
    return value


def _compensation_cell(value: object) -> object:
    value = _nested_cell(value)
    if isinstance(value, list):
        for component in value:
            if isinstance(component, dict) and "period" in component:
                component["period"] = normalize_compensation_period(component["period"])
    return value


def _archived_category(value: object) -> str | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    label = value.get("label") if isinstance(value, dict) else None
    if isinstance(label, str):
        return label.strip() or None
    return None


def _source_times(values: pd.Series) -> pd.Series:
    if isinstance(values.dtype, pd.DatetimeTZDtype):
        normalized: pd.Series = values.dt.tz_convert("UTC")
        return normalized
    text = values.astype("string")
    has_offset = text.str.contains(r"(?:Z|[+-]\d{2}:?\d{2})$", na=False)
    return pd.to_datetime(text.where(has_offset), utc=True, format="ISO8601", errors="coerce")


def _normalize_dataset(df: pd.DataFrame) -> pd.DataFrame:
    """Bring older hosted slices up to the current client schema.

    Dataset schema v2 predates ``Job.global_id``. Derive it the way the model
    does, board included for tenant-scoped providers. Invalid identifiers
    receive the model's UUID fallback instead of producing malformed
    composite IDs.
    """
    if not {"ats_type", "ats_id"}.issubset(df.columns):
        return df
    df = df.copy(deep=False)
    if "occupation" in df:
        labels = df.pop("occupation").map(_archived_category)
        df["job_category"] = df["job_category"].fillna(labels) if "job_category" in df else labels
    for name, decode in (
        ("workload_percentages", _workload_cell), ("compensation_components", _compensation_cell),
        ("education_requirements", _nested_cell),
        ("skill_requirements", _nested_cell), ("locations", _nested_cell),
    ):
        if name in df:
            df[name] = df[name].map(decode, na_action="ignore")
        else:
            df[name] = None
    for name in ("engagement_type", "workplace_type", "job_category"):
        if name not in df:
            df[name] = None
    for name in ("source_created_at", "source_updated_at"):
        if name in df:
            df[name] = _source_times(df[name])
        else:
            df[name] = pd.Series(pd.NaT, index=df.index, dtype="datetime64[us, UTC]")
    if "uuid" not in df:
        df["uuid"] = None
    if "global_id" in df:
        return df

    ats_types = df["ats_type"].astype("string").str.strip()
    ats_ids = df["ats_id"].astype("string").str.strip()
    valid = (
        ats_types.notna()
        & ats_types.ne("")
        & ats_ids.notna()
        & ats_ids.ne("")
        & ~ats_ids.str.contains(r"[\x00-\x1f\x7f]", regex=True, na=False)
    )

    global_ids = pd.Series(index=df.index, dtype="string")
    global_ids.loc[valid] = ats_types.loc[valid].str.cat(ats_ids.loc[valid], sep=":")
    scoped = valid & ats_types.isin(TENANT_SCOPED_ATS)
    if scoped.any() and "url" in df:
        urls = df.loc[scoped, "url"].astype("string")
        global_ids.loc[scoped] = [
            compose_global_id(ats, ats_id, None if pd.isna(url) else url)
            for ats, ats_id, url in zip(ats_types.loc[scoped], ats_ids.loc[scoped], urls, strict=True)
        ]
    invalid_count = int((~valid).sum())
    if invalid_count:
        global_ids.loc[~valid] = [str(uuid4()) for _ in range(invalid_count)]

    # ``df`` is freshly created by the download parser. Insert in place to
    # avoid doubling memory use for the multi-gigabyte full snapshot.
    df.insert(0, "global_id", global_ids)
    return df


def search(
    query: str | None = None,
    *,
    location: str | None = None,
    company: str | None = None,
    ats: ATSType | str | None = None,
    remote: bool | None = None,
    salary_min: float | None = None,
    salary_max: float | None = None,
    experience_max: int | None = None,
    limit: int | None = None,
) -> pd.DataFrame:
    """One-shot convenience wrapper around `Client.search`.

    The default client is cached process-wide so repeated calls reuse the
    downloaded snapshot.
    """
    return _default_client().search(
        query,
        location=location,
        company=company,
        ats=ats,
        remote=remote,
        salary_min=salary_min,
        salary_max=salary_max,
        experience_max=experience_max,
        limit=limit,
    )


def list_ats() -> Iterable[str]:
    """Return source names present in the current hosted manifest."""
    return _default_client().manifest.by_ats.keys()


def find_company(name: str, *, limit: int = 10) -> pd.DataFrame:
    """Find tracked companies by (partial) name or slug.

    One-shot wrapper around :meth:`Client.find_company` — answers
    "which ATS is this company on?" so you can scrape it without
    knowing the ATS landscape:

    >>> row = find_company("openai").iloc[0]
    >>> scraper_for(row).fetch()
    """
    return _default_client().find_company(name, limit=limit)
