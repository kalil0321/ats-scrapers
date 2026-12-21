"""
scrape_jobs.py - Ready-to-use job scraper for ats-scrapers.

Usage:
    py scrape_jobs.py

Demonstrates:
    1. Scraping by URL (auto-detects ATS)
    2. Scraping well-known companies by ATS + slug
    3. Searching the hosted dataset
    4. Saving results to CSV
"""

import csv
import sys
from pathlib import Path

# Add src folder to sys.path for standalone script execution
src_dir = Path(__file__).resolve().parent / "src"
if str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))


def demo_scrape_by_url():
    """Scrape any company by pasting their careers URL."""
    print("\n" + "=" * 60)
    print("DEMO 1: Scrape by careers URL (auto-detects ATS)")
    print("=" * 60)

    from ats_scrapers import get_scraper_for_url

    url = "https://jobs.ashbyhq.com/openai"
    print(f"Scraping: {url}")
    scraper = get_scraper_for_url(url)
    jobs = scraper.fetch()
    print(f"Found {len(jobs)} jobs at OpenAI (Ashby ATS)")
    for job in jobs[:5]:
        print(f"  - {job.title:<55} {job.location or '-'}")
    if len(jobs) > 5:
        print(f"  ... and {len(jobs) - 5} more")
    return jobs


def demo_scrape_specific():
    """Scrape specific companies by ATS and slug."""
    print("\n" + "=" * 60)
    print("DEMO 2: Scrape specific companies by ATS + slug")
    print("=" * 60)

    from ats_scrapers.scrapers import (
        AshbyScraper,
        GreenhouseScraper,
        LeverScraper,
    )

    companies = [
        ("Anthropic", GreenhouseScraper("anthropic")),
        ("Anyscale", LeverScraper("anyscale")),
        ("OpenAI", AshbyScraper("openai")),
    ]

    all_jobs = []
    for name, scraper in companies:
        try:
            jobs = scraper.fetch()
            print(f"  {name:<20} -> {len(jobs):4d} jobs")
            all_jobs.extend(jobs)
        except Exception as e:
            print(f"  {name:<20} -> ERROR: {e}")

    return all_jobs


def demo_search_dataset():
    """Search the hosted 4.2M+ jobs dataset (no scraping needed)."""
    print("\n" + "=" * 60)
    print("DEMO 3: Search hosted dataset (4.2M+ jobs)")
    print("=" * 60)

    from ats_scrapers import search

    print("Searching for 'software engineer' in Greenhouse...")
    try:
        df = search(query="software engineer", ats="greenhouse", limit=20)
        print(f"Found {len(df)} results:")
        print(df[["company", "title", "location"]].to_string(index=False))
        return df
    except Exception as e:
        print(f"Dataset search failed: {e}")
        print("(The hosted dataset requires an internet connection)")
        return None


def save_to_csv(jobs, filename="scraped_jobs.csv"):
    """Save scraped Job objects to a CSV file."""
    if not jobs:
        print("No jobs to save.")
        return

    output = Path(filename)
    fields = [
        "title", "company", "location", "country_iso", "apply_url",
        "salary_min", "salary_max", "salary_currency", "salary_period",
        "employment_type", "is_remote", "posted_at", "ats",
    ]

    with output.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for job in jobs:
            row = {
                "title": job.title,
                "company": job.company,
                "location": job.location,
                "country_iso": job.country_iso,
                "apply_url": job.apply_url,
                "salary_min": job.salary.min_amount if job.salary else "",
                "salary_max": job.salary.max_amount if job.salary else "",
                "salary_currency": job.salary.currency if job.salary else "",
                "salary_period": getattr(job.salary.period, 'value', str(job.salary.period)) if job.salary and getattr(job.salary, 'period', None) else "",
                "employment_type": getattr(job.employment_type, 'value', str(job.employment_type)) if getattr(job, 'employment_type', None) else "",
                "is_remote": job.is_remote,
                "posted_at": job.posted_at.isoformat() if job.posted_at else "",
                "ats": job.ats,
            }
            writer.writerow(row)

    print(f"Saved {len(jobs)} jobs -> {output.resolve()}")


if __name__ == "__main__":
    print("ATS-Scrapers Demo")
    print("Python:", sys.version.split()[0])

    url_jobs = demo_scrape_by_url()
    specific_jobs = demo_scrape_specific()
    demo_search_dataset()

    all_jobs = list(url_jobs or []) + list(specific_jobs or [])
    if all_jobs:
        print("\n" + "=" * 60)
        print("SAVING RESULTS")
        print("=" * 60)
        save_to_csv(all_jobs, "scraped_jobs.csv")

    print("\nDone!")
