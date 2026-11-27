FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DEBIAN_FRONTEND=noninteractive \
    CHROME_BIN=/usr/bin/chromium \
    CHROMEDRIVER_PATH=/usr/bin/chromedriver \
    INSTALING_HEADLESS=1

# Chromium + chromedriver potrzebne do Selenium w trybie headless.
RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        chromium-driver \
        fonts-liberation \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

ENV PORT=5000 \
    DATA_DIR=/app/data
RUN mkdir -p /app/data

EXPOSE 5000

# Jeden worker + watki: kolejka zadan trzymana jest w pamieci procesu,
# dlatego dla spojnosci kolejki uzywamy dokladnie jednego workera gunicorna.
CMD ["sh", "-c", "gunicorn -w 1 --threads 8 --timeout 0 -b 0.0.0.0:${PORT} app:app"]
