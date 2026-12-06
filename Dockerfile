FROM python:3.12-slim

WORKDIR /app

# Install dependencies
COPY pyproject.toml ./
RUN pip install --no-cache-dir --break-system-packages fastapi uvicorn httpx aiosqlite python-dotenv cryptography

# Copy application code
COPY app/ ./app/

# Create data directory for the SQLite cache
RUN mkdir -p /data

# Run as non-root user
RUN useradd -m appuser && chown -R appuser /app /data
USER appuser

EXPOSE 8090

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090"]
