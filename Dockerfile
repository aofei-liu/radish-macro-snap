FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

# Install Python dependencies first for better layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy app source, seed nutrition map (fallback only), and mobile PWA assets
COPY src ./src
COPY web ./web
COPY data/radish_nutrition_map.json ./data/radish_nutrition_map.json
RUN mkdir -p /app/output /app/data/images

# Run as non-root user
RUN useradd -m appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080

# Cloud Run injects $PORT (defaults to 8080)
CMD ["sh", "-c", "exec uvicorn src.service:app --host 0.0.0.0 --port ${PORT:-8080}"]
