# Pinned by digest for reproducible builds. Re-pin periodically (or move to a
# specific version tag) to pick up base-image security updates.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app

# Install dependencies from the pinned lockfile export (exact versions)
COPY requirements.txt ./
RUN pip install --no-cache-dir --break-system-packages -r requirements.txt

# Copy application code
COPY app/ ./app/

# Create data directory for the SQLite cache
RUN mkdir -p /data

# Run as non-root user
RUN useradd -m appuser && chown -R appuser /app /data
USER appuser

# Don't write __pycache__ into the (optionally) read-only rootfs.
ENV PYTHONDONTWRITEBYTECODE=1

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=3).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090"]
