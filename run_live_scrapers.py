"""
run_live_scrapers.py - Mass Live ATS Job Ingestion Pipeline into WorkSphere.

Scrapes live, real job postings across 43 ATS platforms & 63,000+ companies from
the ats-companies dataset and ingests them directly into the WorkSphere backend API.

Usage:
    python run_live_scrapers.py [--limit-per-ats N] [--ats ATS_NAME] [--all]
"""

import argparse
import csv
import json
import os
import sys
import time
import uuid
import urllib.request
import urllib.error
from pathlib import Path

# Add src folder to sys.path for standalone script execution
src_dir = Path(__file__).resolve().parent / "src"
if str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

from ats_scrapers.scrapers import ScraperRegistry, get_scraper

WORKSPHERE_API = os.getenv("WORKSPHERE_API", "http://localhost:4000/api/v1/ingestion/jobs")
API_KEY = os.getenv("WORKSPHERE_API_KEY", "worksphere-secret-key-for-scrapers")


def read_companies_csv(csv_path):
    companies = []
    if not os.path.exists(csv_path):
        return companies

    with open(csv_path, mode="r", encoding="utf-8", errors="ignore") as f:
        reader = csv.DictReader(f)
        for row in reader:
            slug = (row.get("slug") or "").strip()
            name = (row.get("name") or slug).strip()
            if slug:
                companies.append({"name": name, "slug": slug})
    return companies


def ingest_company_jobs(ats_name, company_name, slug):
    if not ScraperRegistry.has_scraper(ats_name):
        return 0

    try:
        scraper = get_scraper(ats_name, slug)
        raw_jobs = scraper.fetch()
        if not raw_jobs:
            return 0

        print(f"  [OK] Fetched {len(raw_jobs)} live jobs from {company_name} ({slug})")

        batch_key = f"live-{ats_name}-{slug}-{uuid.uuid4().hex[:6]}"
        formatted_jobs = []

        # Process all jobs without artificial truncation
        for job in raw_jobs:
            posted_str = None
            if hasattr(job, 'posted_at') and job.posted_at:
                try:
                    posted_str = job.posted_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                except Exception:
                    posted_str = None

            # Get apply link
            apply_url_val = getattr(job, 'apply_url', None) or getattr(job, 'url', None)
            apply_url_str = str(apply_url_val) if apply_url_val else f"https://jobs.{slug}.com"

            # Parse location details
            loc_val = getattr(job, 'location', None)
            loc_str = str(loc_val).strip() if loc_val else None
            is_remote_val = bool(getattr(job, 'is_remote', False))
            
            # Determine work type
            work_type = "remote" if is_remote_val or (loc_str and "remote" in loc_str.lower()) else (
                "hybrid" if loc_str and "hybrid" in loc_str.lower() else "onsite"
            )

            # Determine city and country
            country_iso = str(getattr(job, 'country_iso', None) or "").strip().upper() or None
            
            # Extract description
            desc_val = getattr(job, 'description', None)
            desc_str = str(desc_val).strip() if desc_val else f"Full job position for {job.title} at {company_name}."

            formatted_jobs.append({
                "source_job_id": str(getattr(job, 'ats_id', None) or getattr(job, 'global_id', None) or f"{slug}-{uuid.uuid4().hex[:6]}"),
                "title": str(job.title),
                "company": str(getattr(job, 'company', None) or company_name),
                "company_url": f"https://www.{slug}.com",
                "location": loc_str or ("Remote" if work_type == "remote" else "Worldwide"),
                "location_city": loc_str if loc_str and loc_str not in ("Remote", "Worldwide") else None,
                "location_country": country_iso or "US",
                "is_remote": is_remote_val,
                "work_type": work_type,
                "employment_type": "full_time",
                "description": desc_str,
                "apply_url": apply_url_str,
                "source_ats": ats_name.lower(),
                "posted_at": posted_str,
            })

        # Chunk payload into batches of 100 jobs to avoid HTTP 413 Body Too Large errors
        BATCH_SIZE = 100
        total_accepted_for_company = 0

        for i in range(0, len(formatted_jobs), BATCH_SIZE):
            chunk = formatted_jobs[i:i + BATCH_SIZE]
            chunk_batch_key = f"{batch_key}-{i // BATCH_SIZE}"
            
            payload = {
                "batch_key": chunk_batch_key,
                "source_ats": ats_name.lower(),
                "jobs": chunk,
            }

            req = urllib.request.Request(
                WORKSPHERE_API,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": API_KEY,
                },
                method="POST"
            )

            try:
                with urllib.request.urlopen(req) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    accepted = data.get('accepted', 0)
                    total_accepted_for_company += accepted
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8")
                print(f"  [ERROR] HTTP {e.code} for {company_name} (chunk {i // BATCH_SIZE}): {body}")
            except Exception as e:
                print(f"  [ERROR] Chunk request error for {company_name}: {e}")

        if total_accepted_for_company > 0:
            print(f"  [SUCCESS] Ingested {total_accepted_for_company} accepted jobs for {company_name}.")

        return total_accepted_for_company

    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        print(f"  [ERROR] HTTP {e.code} for {company_name}: {body}")
        return 0
    except Exception as e:
        # Silently skip unsupported or dead company URLs
        return 0


def main():
    parser = argparse.ArgumentParser(description="WorkSphere Mass Live ATS Job Ingestion Runner")
    parser.add_argument("--limit-per-ats", type=int, default=5, help="Companies to scrape per ATS (default: 5, set 0 for all)")
    parser.add_argument("--ats", type=str, default=None, help="Filter for specific ATS name (e.g. greenhouse, lever, ashby)")
    parser.add_argument("--all", action="store_true", help="Scrape all 63,000+ companies across all ATS platforms")
    args = parser.parse_args()

    limit = 0 if args.all else args.limit_per_ats

    companies_dir = Path(__file__).resolve().parent / "ats-companies"
    if not companies_dir.exists():
        print("Error: ats-companies directory not found.")
        sys.exit(1)

    print("=" * 65)
    print("WorkSphere Mass ATS Ingestion Pipeline")
    print(f"Target ATS: {args.ats.upper() if args.ats else 'All 43 ATS Platforms'}")
    print(f"Limit per ATS: {limit if limit > 0 else 'UNLIMITED (All 63,000+ companies)'}")
    print("=" * 65)

    total_ingested = 0
    start_time = time.time()

    csv_files = sorted(list(companies_dir.glob("*.csv")))
    for csv_file in csv_files:
        ats_name = csv_file.stem.lower()
        if args.ats and args.ats.lower() != ats_name:
            continue

        if not ScraperRegistry.has_scraper(ats_name):
            continue

        companies = read_companies_csv(csv_file)
        if not companies:
            continue

        target_companies = companies[:limit] if limit > 0 else companies
        print(f"\n[+] [{ats_name.upper()}] Scraping {len(target_companies)} companies (out of {len(companies)} in dataset)...")

        ats_ingested = 0
        for comp in target_companies:
            count = ingest_company_jobs(ats_name, comp["name"], comp["slug"])
            ats_ingested += count
            time.sleep(0.1)

        total_ingested += ats_ingested

    duration = round(time.time() - start_time, 2)
    print("\n" + "=" * 65)
    print(f"Pipeline Complete: {total_ingested} real jobs ingested in {duration}s!")
    print("=" * 65)


if __name__ == "__main__":
    main()
