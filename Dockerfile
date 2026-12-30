FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -m botuser
COPY bot.py .
USER botuser
CMD ["python", "bot.py"]
