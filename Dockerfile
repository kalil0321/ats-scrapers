# Multi-stage Dockerfile for ats-scrapers
FROM python:3.11-slim AS base

# Prevent Python from writing bytecode and enable unbuffered logging
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive

# Set working directory
WORKDIR /app

# Install system dependencies required for cloakbrowser / Chromium execution & build tools
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    git \
    ca-certificates \
    libnss3 \
    libatk-bridge2.0-0 \
    libcups2 \
    libdrm2 \
    libxkbcommon0 \
    libcomposite0 \
    libxcomposite1 \
    libxdamage1 \
    libxrandr2 \
    libgbm1 \
    libpango-1.0-0 \
    libasound2 \
    libxfixes3 \
    libatk1.0-0 \
    libgdk-pixbuf2.0-0 \
    libgtk-3-0 \
    fonts-liberation \
    xdg-utils \
    && rm -rf /var/lib/apt/lists/*

# Install uv package manager for ultra-fast dependency installation
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Copy pyproject.toml, uv.lock, and pipeline/requirements.txt first for Docker caching
COPY pyproject.toml uv.lock ./
COPY pipeline/requirements.txt ./pipeline/requirements.txt

# Install core and pipeline dependencies using uv
RUN uv pip install --system -r pipeline/requirements.txt
RUN uv pip install --system ".[all]"

# Copy source code and company tenant lists
COPY src/ ./src/
COPY pipeline/ ./pipeline/
COPY scripts/ ./scripts/
COPY ats-companies/ ./ats-companies/

# Pre-install library package in editable or system mode
RUN uv pip install --system --no-deps -e .

# Create directory for output datasets and cache
RUN mkdir -p /app/data /app/.cache

# Set default execution command
CMD ["python", "scripts/run_pipeline.py", "--help"]
