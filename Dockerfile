FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 QUIZ_DB_PATH=/app/data/quiz.db
# tesseract + Arabic data for image OCR
RUN apt-get update && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-ara \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd -m botuser && mkdir -p /app/data && chown -R botuser /app
COPY *.py ./
COPY assets ./assets
USER botuser
CMD ["python", "bot.py"]
