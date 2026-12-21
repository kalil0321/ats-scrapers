"""
trigger_server.py — WorkSphere Real-Time Scraper Trigger Server

A FastAPI HTTP service that receives search triggers from the WorkSphere
platform and runs ATS scrapers in the background, writing results directly
into the shared PostgreSQL database.

Start with:
    python -m uvicorn trigger_server:app --host 0.0.0.0 --port 8001
"""

import sys
from pathlib import Path

# Ensure ats-scrapers directory is on sys.path
_root = Path(__file__).resolve().parent
if str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

from fastapi import FastAPI, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional
from datetime import datetime, timezone
from dotenv import load_dotenv
import os

load_dotenv()

from run_pipeline import run_scrape_pipeline  # noqa: E402 (after env load)

app = FastAPI(title="WorkSphere Scraper Trigger Server", version="1.0.0")

# Allow WorkSphere API and web app to call this service
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://localhost:4000", "*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class ScrapeRequest(BaseModel):
    query: str
    domain: str
    location: Optional[str] = ""
    limit: int = 50
    request_id: str  # UUID from Module 1, used for SSE correlation


@app.post("/trigger-scrape", status_code=202)
async def trigger_scrape(req: ScrapeRequest, background_tasks: BackgroundTasks):
    """
    Accept a scrape trigger from WorkSphere platform.
    Immediately returns 202 Accepted, runs the scraper pipeline in background.
    """
    print(f"[TRIGGER] Received scrape request: id={req.request_id} query={req.query!r} domain={req.domain!r}")
    background_tasks.add_task(run_scrape_pipeline, req)
    return {"status": "accepted", "request_id": req.request_id}


@app.get("/health")
async def health():
    """Health check endpoint."""
    return {
        "status": "ok",
        "service": "worksphere-scraper-trigger",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/")
async def root():
    return {
        "name": "WorkSphere Scraper Trigger Server",
        "version": "1.0.0",
        "endpoints": {
            "POST /trigger-scrape": "Trigger a background scrape",
            "GET /health": "Health check",
        }
    }
