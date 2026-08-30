# =============================================================================
# TOPVOICE AI - Production Docker Image
# Multi-platform audio mastering & neural voice processing engine
# =============================================================================
FROM python:3.11-slim-bookworm

# Install system dependencies, FFmpeg with codecs, libsoxr and rubberband
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    sox \
    libsoxr0 \
    libsndfile1 \
    rubberband-cli \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python requirements
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt && \
    pip install --no-cache-dir fastapi uvicorn[standard] python-multipart httpx

# Copy full application source code
COPY . .

# Create non-root user and shared temporary workdir
RUN useradd -m -u 1000 appuser && \
    mkdir -p /tmp/topvoice_web && \
    chown -R appuser:appuser /app /tmp/topvoice_web

USER appuser

ENV PYTHONUNBUFFERED=1
ENV TOPVOICE_HOST=0.0.0.0
ENV TOPVOICE_PORT=8000
ENV TOPVOICE_WORK_DIR=/tmp/topvoice_web

EXPOSE 8000

# Healthcheck
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD curl -f http://localhost:8000/api/health || exit 1

CMD ["python", "web/server.py"]
