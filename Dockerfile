FROM python:3.14-slim-trixie

ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY dartboard ./dartboard

RUN pip install --no-cache-dir .

CMD ["dartboard", "--daemon", "--config-path", "/app/config.json"]
