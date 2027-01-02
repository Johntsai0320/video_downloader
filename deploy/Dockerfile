FROM python:3.12-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.6 /uv /usr/local/bin/uv

WORKDIR /app

COPY deploy/requirements.txt ./requirements.txt
RUN uv pip install --system --no-cache -r requirements.txt

COPY src ./src
COPY docs/index.html ./docs/index.html
COPY web_app.py .

ENV CLOUD_ENV=1
ENV AUTO_CLEANUP=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

EXPOSE 8000

CMD ["sh", "-c", "uvicorn src.web.app:app --host 0.0.0.0 --port ${PORT:-8000}"]
