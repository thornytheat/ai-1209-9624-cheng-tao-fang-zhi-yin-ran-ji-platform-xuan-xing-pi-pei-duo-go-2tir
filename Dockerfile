FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

COPY pyproject.toml requirements.txt ./
COPY config ./config
COPY src ./src
COPY tests ./tests

EXPOSE 8000

CMD ["python3", "-m", "textile_loom_select.cli", "serve", "--host", "0.0.0.0", "--port", "8000"]
