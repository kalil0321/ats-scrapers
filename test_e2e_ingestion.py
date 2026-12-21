import json
import uuid
import urllib.request
import urllib.error
import sys
from pathlib import Path

# Add src folder to sys.path for standalone script execution
src_dir = Path(__file__).resolve().parent / "src"
if str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

from ats_scrapers.scrapers import GreenhouseScraper

WORKSPHERE_API = "http://localhost:4000/api/v1/ingestion/jobs"
API_KEY = "worksphere-secret-key-for-scrapers"


def main():
    print("=" * 60)
    print("1. Scraping live jobs from Anthropic via GreenhouseScraper...")
    print("=" * 60)

    scraper = GreenhouseScraper("anthropic")
    raw_jobs = scraper.fetch()[:5]
    print(f"Scraped {len(raw_jobs)} live jobs from Anthropic")

    batch_key = f"test-batch-{uuid.uuid4().hex[:8]}"
    formatted_jobs = []

    for job in raw_jobs:
        formatted_jobs.append({
            "source_job_id": job.ats_id or f"gh-{uuid.uuid4().hex[:6]}",
            "title": job.title,
            "company": job.company or "Anthropic",
            "company_url": "https://www.anthropic.com",
            "location": job.location or "San Francisco, CA",
            "location_country": job.country_iso or "US",
            "is_remote": job.is_remote or False,
            "work_type": "remote" if job.is_remote else "onsite",
            "employment_type": "full_time",
            "description": (job.description or "We are looking for an exceptional engineer to join Anthropic.")[:5000],
            "apply_url": job.apply_url or "https://boards.greenhouse.io/anthropic",
            "source_ats": job.ats_type or "greenhouse",
            "posted_at": (job.posted_at.strftime("%Y-%m-%dT%H:%M:%SZ") if job.posted_at else None),
        })

    payload = {
        "batch_key": batch_key,
        "source_ats": "greenhouse",
        "jobs": formatted_jobs,
    }

    print(f"\nBatch key: {batch_key}")
    print(f"Jobs to ingest: {len(formatted_jobs)}")

    print("\n" + "=" * 60)
    print("2. Sending Batch to WorkSphere Ingestion API...")
    print("=" * 60)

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
            print("Status:", resp.status)
            print("Result:", json.dumps(data, indent=2))

            batch_id = data.get("batchId")
            if batch_id:
                print("\n" + "=" * 60)
                print(f"3. Checking Batch Status: {batch_id}")
                print("=" * 60)
                status_url = f"http://localhost:4000/api/v1/ingestion/jobs/status/{batch_id}"
                status_req = urllib.request.Request(status_url, headers={"x-api-key": API_KEY})
                with urllib.request.urlopen(status_req) as s_resp:
                    status_data = json.loads(s_resp.read().decode("utf-8"))
                    print("Batch Status:", json.dumps(status_data, indent=2))

                print("\n" + "=" * 60)
                print("4. Verifying jobs visible in public API...")
                print("=" * 60)
                jobs_req = urllib.request.Request("http://localhost:4000/api/v1/jobs")
                with urllib.request.urlopen(jobs_req) as jr:
                    jobs_data = json.loads(jr.read().decode("utf-8"))
                    jobs_list = jobs_data.get("jobs") or jobs_data.get("data") or jobs_data
                    if isinstance(jobs_list, list):
                        print(f"Total jobs in WorkSphere: {len(jobs_list)}")
                        for j in jobs_list[:3]:
                            t = j.get("title", "-")
                            src = j.get("source_ats", j.get("source", "-"))
                            print(f"  - {t} [{src}]")
                    else:
                        print("Jobs API response:", json.dumps(jobs_data, indent=2)[:800])

    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        print(f"HTTP Error {e.code}: {body}")
    except urllib.error.URLError as e:
        print(f"Connection Error: {e.reason}")
        print("Make sure WorkSphere backend is running on port 4000.")


if __name__ == "__main__":
    main()
