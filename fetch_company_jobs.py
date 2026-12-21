"""
fetch_company_jobs.py — Extract & inspect jobs for ONE company from any ATS source.

Usage examples
--------------
# 3D.aero from join.com  (use the company slug, not the full URL)
    py fetch_company_jobs.py --ats join_com --slug 3d-aero

# Anthropic from Greenhouse
    py fetch_company_jobs.py --ats greenhouse --slug anthropic

# OpenAI from Ashby
    py fetch_company_jobs.py --ats ashby --slug openai

# Show only first 10 jobs, print full description
    py fetch_company_jobs.py --ats greenhouse --slug stripe --limit 10 --full-desc

# Save to JSON file as well
    py fetch_company_jobs.py --ats lever --slug anyscale --save jobs.json

# List all available ATS sources
    py fetch_company_jobs.py --list-ats
"""

from __future__ import annotations

import argparse
import json
import sys
import textwrap
from pathlib import Path

# ── path bootstrap ────────────────────────────────────────────────────────────
_root = Path(__file__).resolve().parent
_src = _root / "src"
for p in (_root, _src):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

# Ensure Windows terminal outputs UTF-8 cleanly
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ── colour helpers ────────────────────────────────────────────────────────────
try:
    import colorama
    colorama.init(autoreset=True)
    C = {
        "header":  "\033[1;96m",   # bold cyan
        "title":   "\033[1;93m",   # bold yellow
        "key":     "\033[0;92m",   # green
        "val":     "\033[0;97m",   # white
        "dim":     "\033[0;90m",   # grey
        "warn":    "\033[0;91m",   # red
        "sep":     "\033[0;94m",   # blue
        "reset":   "\033[0m",
    }
except ImportError:
    C = {k: "" for k in ("header","title","key","val","dim","warn","sep","reset")}


def _c(style: str, text: str) -> str:
    return f"{C[style]}{text}{C['reset']}"


SEP_WIDE  = "=" * 80
SEP_THIN  = "-" * 80


# ── formatting helpers ────────────────────────────────────────────────────────

def _fmt_salary(job) -> str:
    s = getattr(job, "salary", None)
    if not s:
        return "--"
    lo  = getattr(s, "min_amount", None)
    hi  = getattr(s, "max_amount", None)
    cur = getattr(s, "currency", "") or ""
    per = getattr(s, "period", None)
    per_str = getattr(per, "value", str(per)) if per else ""
    parts = []
    if lo or hi:
        rng = f"{lo or '?'} -- {hi or '?'}"
        parts.append(f"{cur} {rng}".strip())
    if per_str:
        parts.append(f"/ {per_str}")
    return " ".join(parts) if parts else "--"


def _fmt_emp_type(job) -> str:
    et = getattr(job, "employment_type", None)
    if et is None:
        return "--"
    return getattr(et, "value", str(et))


def _fmt_bool(val) -> str:
    if val is True:
        return "Yes"
    if val is False:
        return "No"
    return "--"


def _wrap(text: str, width: int = 100, indent: int = 4) -> str:
    prefix = " " * indent
    return textwrap.fill(text, width=width, initial_indent=prefix, subsequent_indent=prefix)


def _truncate(text: str | None, chars: int = 500) -> str:
    if not text:
        return "(no description)"
    text = text.strip()
    if len(text) <= chars:
        return text
    return text[:chars].rstrip() + f" ... [{len(text):,} chars total]"


def print_job(idx: int, job, full_desc: bool = False) -> None:
    """Pretty-print a single Job object to stdout."""
    print(_c("sep", SEP_WIDE))
    print(_c("title", f"  [{idx}] {job.title}"))
    print(_c("sep", SEP_THIN))

    fields = [
        ("Company",         getattr(job, "company", "--") or "--"),
        ("ATS",             str(getattr(job, "ats", "--"))),
        ("Location",        getattr(job, "location", None) or "--"),
        ("Country ISO",     getattr(job, "country_iso", None) or "--"),
        ("Remote",          _fmt_bool(getattr(job, "is_remote", None))),
        ("Employment Type", _fmt_emp_type(job)),
        ("Seniority",       getattr(job, "seniority", None) or "--"),
        ("Department",      getattr(job, "department", None) or "--"),
        ("Posted At",       str(getattr(job, "posted_at", None) or "--")),
        ("Expires At",      str(getattr(job, "expires_at", None) or "--")),
        ("Salary",          _fmt_salary(job)),
        ("Apply URL",       getattr(job, "apply_url", None) or "--"),
        ("Job ID",          getattr(job, "job_id", None) or "--"),
        ("Logo URL",        getattr(job, "company_logo_url", None) or "--"),
        ("Language",        getattr(job, "language", None) or "--"),
    ]

    for key, val in fields:
        print(f"  {_c('key', key + ':'): <28} {_c('val', str(val))}")

    print()
    print(f"  {_c('key', 'Description:')}")
    desc = getattr(job, "description", None)
    if full_desc:
        if desc:
            for line in desc.strip().splitlines():
                print(f"    {line}")
        else:
            print("    (no description)")
    else:
        print(_wrap(_truncate(desc, 500)))
    print()


def print_summary(jobs: list, source: str, slug: str) -> None:
    total = len(jobs)
    with_desc   = sum(1 for j in jobs if getattr(j, "description", None) and len(str(j.description).strip()) > 30)
    remote      = sum(1 for j in jobs if getattr(j, "is_remote", False))
    with_salary = sum(1 for j in jobs if getattr(j, "salary", None))

    print(_c("sep", SEP_WIDE))
    print(_c("header", f"  SUMMARY  --  {source.upper()}  /  {slug}"))
    print(_c("sep", SEP_THIN))
    print(f"  {'Total jobs:':<28} {_c('title', str(total))}")
    pct = 100 * with_desc // total if total else 0
    print(f"  {'With description:':<28} {_c('title', str(with_desc))}  ({pct}%)")
    print(f"  {'Remote:':<28} {_c('title', str(remote))}")
    print(f"  {'With salary:':<28} {_c('title', str(with_salary))}")
    print(_c("sep", SEP_WIDE))


# ── save helpers ──────────────────────────────────────────────────────────────

def job_to_dict(job) -> dict:
    s = getattr(job, "salary", None)
    return {
        "title":            getattr(job, "title", None),
        "company":          getattr(job, "company", None),
        "ats":              str(getattr(job, "ats", None)),
        "location":         getattr(job, "location", None),
        "country_iso":      getattr(job, "country_iso", None),
        "is_remote":        getattr(job, "is_remote", None),
        "employment_type":  _fmt_emp_type(job),
        "seniority":        getattr(job, "seniority", None),
        "department":       getattr(job, "department", None),
        "posted_at":        str(getattr(job, "posted_at", None) or ""),
        "expires_at":       str(getattr(job, "expires_at", None) or ""),
        "salary_min":       getattr(s, "min_amount", None) if s else None,
        "salary_max":       getattr(s, "max_amount", None) if s else None,
        "salary_currency":  getattr(s, "currency", None) if s else None,
        "salary_period":    getattr(getattr(s, "period", None), "value", None) if s else None,
        "apply_url":        getattr(job, "apply_url", None),
        "job_id":           getattr(job, "job_id", None),
        "company_logo_url": getattr(job, "company_logo_url", None),
        "language":         getattr(job, "language", None),
        "description":      getattr(job, "description", None),
    }


# ── main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch & inspect jobs for ONE company from any ATS source.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--ats",       metavar="ATS",  help="ATS source key, e.g. join_com, greenhouse, lever")
    parser.add_argument("--slug",      metavar="SLUG", help="Company slug on that ATS, e.g. 3d-aero, anthropic")
    parser.add_argument("--url",       metavar="URL",  help="Full careers URL (auto-detects ATS + slug)")
    parser.add_argument("--limit",     metavar="N",    type=int, default=0,
                        help="Print only the first N jobs (0 = all)")
    parser.add_argument("--full-desc", action="store_true",
                        help="Print the full job description (default: truncated to 500 chars)")
    parser.add_argument("--save",      metavar="FILE",
                        help="Save all jobs to this JSON file in addition to printing")
    parser.add_argument("--no-print",  action="store_true",
                        help="Skip the per-job print (useful with --save only)")
    parser.add_argument("--list-ats",  action="store_true",
                        help="Print all registered ATS keys and exit")
    args = parser.parse_args()

    from ats_scrapers.scrapers import ScraperRegistry

    if args.list_ats:
        print(_c("header", "\nAvailable ATS sources:\n"))
        for ats in sorted(ScraperRegistry.all()):
            print(f"  {_c('key', ats.value)}")
        print()
        return

    if args.url:
        try:
            from ats_scrapers import get_scraper_for_url
            scraper = get_scraper_for_url(args.url)
        except Exception as exc:
            print(_c("warn", f"ERROR: Could not detect ATS from URL -- {exc}"))
            sys.exit(1)
        source = str(scraper.ats)
        slug   = scraper.company_slug
    elif args.ats and args.slug:
        try:
            scraper_cls = ScraperRegistry.get(args.ats)
        except Exception as exc:
            print(_c("warn", f"ERROR: {exc}"))
            sys.exit(1)
        scraper = scraper_cls(args.slug)
        source  = args.ats
        slug    = args.slug
    else:
        parser.print_help()
        print(_c("warn", "\nERROR: Provide --ats + --slug  OR  --url  OR  --list-ats\n"))
        sys.exit(1)

    print(_c("header", f"\n  Fetching jobs ...  ATS={source!r}  slug={slug!r}\n"))

    try:
        jobs = scraper.fetch()
    except Exception as exc:
        print(_c("warn", f"\nERROR during fetch: {exc}"))
        sys.exit(1)

    if not jobs:
        print(_c("warn", "  No jobs found."))
        return

    display = jobs[: args.limit] if args.limit else jobs

    if not args.no_print:
        for i, job in enumerate(display, 1):
            print_job(i, job, full_desc=args.full_desc)

    print_summary(jobs, source, slug)

    if args.limit and len(jobs) > args.limit:
        print(f"  (showing {args.limit} of {len(jobs)} total jobs -- use --limit 0 to see all)\n")

    if args.save:
        out_path = Path(args.save)
        data = [job_to_dict(j) for j in jobs]
        out_path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        print(_c("key", f"  Saved {len(jobs)} jobs --> {out_path.resolve()}\n"))


if __name__ == "__main__":
    main()
