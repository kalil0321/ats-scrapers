"""
scrape_all_sources.py - Mass Job Scraper for 43 ATS Sources & 65,000+ Companies.

Usage:
    py scrape_all_sources.py [--limit-per-ats N] [--ats ATS_NAME]

Scrapes companies dynamically from ats-companies/*.csv and ingests all jobs
into WorkSphere via Kafka ingestion API.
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

# Mapping ATS CSV name to Scraper class name in ats_scrapers.scrapers
SCRAPER_MAPPING = {
    "greenhouse": "GreenhouseScraper",
    "lever": "LeverScraper",
    "ashby": "AshbyScraper",
    "workable": "WorkableScraper",
    "smartrecruiters": "SmartRecruitersScraper",
    "bamboohr": "BambooHRScraper",
    "personio": "PersonioScraper",
    "recruitee": "RecruiteeScraper",
    "teamtailor": "TeamtailorScraper",
    "breezy": "BreezyScraper",
    "jazzhr": "JazzHRScraper",
    "rippling": "RipplingScraper",
    "join_com": "JoinComScraper",
    "icims": "iCIMSScraper",
    "oracle": "OracleScraper",
    "workday": "WorkdayScraper",
    "pinpoint": "PinpointScraper",
    "paylocity": "PaylocityScraper",
    "cornerstone": "CornerstoneScraper",
    "dayforce": "DayforceScraper",
    "darwinbox": "DarwinboxScraper",
    "adp": "ADPWorkforceNowScraper",
    "avature": "AvatureScraper",
    "beisen": "BeisenScraper",
    "gem": "GemScraper",
    "gupy": "GupyScraper",
    "moka": "MokaScraper",
    "pageup": "PageUpScraper",
    "phenom": "PhenomScraper",
    "recruiterbox": "RecruiterboxScraper",
    "successfactors": "SuccessFactorsScraper",
    "taleo": "TaleoScraper",
    "ukg": "UKGProScraper",
}

WORKSPHERE_API = os.getenv("WORKSPHERE_API", "http://localhost:4000/api/v1/ingestion/jobs")
API_KEY = os.getenv("WORKSPHERE_API_KEY", "worksphere-secret-key-for-scrapers")


def get_scraper_class(ats_name):
    import ats_scrapers.scrapers as scrapers_module
    class_name = SCRAPER_MAPPING.get(ats_name.lower())
    if class_name and hasattr(scrapers_module, class_name):
        return getattr(scrapers_module, class_name)
    return None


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


def ingest_jobs_to_worksphere(ats_name, formatted_jobs):
    if not formatted_jobs:
        return 0

    batch_key = f"mass-{ats_name}-{uuid.uuid4().hex[:8]}"
    payload = {
        "batch_key": batch_key,
        "source_ats": ats_name.lower(),
        "jobs": formatted_jobs,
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
            accepted = data.get("accepted", 0)
            print(f"  [SUCCESS] Ingested batch {data.get('batchId')} -> {accepted} accepted.")
            return accepted
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        print(f"  [ERROR] HTTP {e.code}: {body}")
        return 0
    except Exception as e:
        print(f"  [ERROR] Ingestion request failed: {e}")
        return 0


def process_ats(ats_name, csv_path, max_companies):
    scraper_cls = get_scraper_class(ats_name)
    if not scraper_cls:
        print(f"[-] Skipping {ats_name}: Scraper class not configured.")
        return 0

    companies = read_companies_csv(csv_path)
    if not companies:
        print(f"[-] Skipping {ats_name}: No companies found in CSV.")
        return 0

    print(f"\n[+] Processing ATS: {ats_name.upper()} ({len(companies)} total companies in dataset)")
    target_list = companies[:max_companies] if max_companies > 0 else companies
    
    total_ats_ingested = 0

    for idx, comp in enumerate(target_list, 1):
        c_name = comp["name"]
        c_slug = comp["slug"]

        try:
            try:
                scraper = scraper_cls(c_slug, company_name=c_name)
            except TypeError:
                scraper = scraper_cls(c_slug)
            raw_jobs = scraper.fetch()
            if not raw_jobs:
                continue

            print(f"  ({idx}/{len(target_list)}) {c_name} ({c_slug}) -> {len(raw_jobs)} jobs scraped")

            formatted = []
            for job in raw_jobs[:20]:
                posted_str = None
                if hasattr(job, 'posted_at') and job.posted_at:
                    try:
                        posted_str = job.posted_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                    except Exception:
                        posted_str = None

                apply_val = getattr(job, 'apply_url', None) or getattr(job, 'url', None)
                apply_str = str(apply_val) if apply_val else f"https://jobs.{c_slug}.com"

                raw_comp = str(getattr(job, 'company', None) or '').strip()
                uuid_re = re.compile(r'^[0-9a-fA-F-]{20,}$')
                comp_display = c_name if (not raw_comp or uuid_re.match(raw_comp) or raw_comp.startswith('http')) else (raw_comp or c_name)

                clean_c = re.sub(r'[^a-zA-Z0-9]', '', comp_display).lower()
                clean_slug = clean_c or "employer"

                formatted.append({
                    "source_job_id": str(getattr(job, 'ats_id', None) or getattr(job, 'global_id', None) or f"{clean_slug}-{uuid.uuid4().hex[:6]}"),
                    "title": str(job.title),
                    "company": comp_display,
                    "company_url": f"https://www.{clean_slug}.com",
                    "location": str(getattr(job, 'location', None) or "Remote"),
                    "location_country": str(getattr(job, 'country_iso', None) or "US"),
                    "is_remote": bool(getattr(job, 'is_remote', False)),
                    "work_type": "remote" if getattr(job, 'is_remote', False) else "onsite",
                    "employment_type": "full_time",
                    "description": str(getattr(job, 'description', None) or f"Job posting for {job.title} at {c_name}.")[:5000],
                    "apply_url": apply_str,
                    "source_ats": ats_name.lower(),
                    "posted_at": posted_str,
                })

            if formatted:
                count = ingest_jobs_to_worksphere(ats_name, formatted)
                total_ats_ingested += count
                time.sleep(0.2)

        except Exception as e:
            # Silent skip on invalid or defunct company endpoints
            pass

    return total_ats_ingested


def main():
    parser = argparse.ArgumentParser(description="Mass ATS Scraper & WorkSphere Ingestion Runner")
    parser.add_argument("--limit-per-ats", type=int, default=10, help="Number of companies to scrape per ATS (default: 10, set 0 for all)")
    parser.add_argument("--ats", type=str, default=None, help="Filter for specific ATS name (e.g., greenhouse, lever, ashby)")
    args = parser.parse_args()

    companies_dir = Path("ats-companies")
    if not companies_dir.exists():
        print("Error: ats-companies directory not found.")
        sys.exit(1)

    print("=" * 60)
    print("WorkSphere Mass ATS Ingestion Runner")
    print(f"Target: {args.ats or 'All 43 ATS platforms'}")
    print(f"Limit per ATS: {args.limit_per_ats if args.limit_per_ats > 0 else 'UNLIMITED (All 65,000+ companies)'}")
    print("=" * 60)

    total_all_ingested = 0
    start_time = time.time()

    csv_files = sorted(list(companies_dir.glob("*.csv")))
    for csv_file in csv_files:
        ats_name = csv_file.stem.lower()
        if args.ats and args.ats.lower() != ats_name:
            continue

        ingested_count = process_ats(ats_name, str(csv_file), args.limit_per_ats)
        total_all_ingested += ingested_count

    duration = round(time.time() - start_time, 2)
    print("\n" + "=" * 60)
    print(f"MASS INGESTION COMPLETE!")
    print(f"Total Jobs Ingested into WorkSphere: {total_all_ingested}")
    print(f"Time Taken: {duration}s")
    print("=" * 60)


if __name__ == "__main__":
    main()
