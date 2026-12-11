FROM python:3.12-slim

WORKDIR /srv

ENV POETRY_VIRTUALENVS_CREATE=false \
    POETRY_NO_INTERACTION=1 \
    POETRY_NO_ANSI=1

COPY pyproject.toml poetry.lock ./
RUN pip install --no-cache-dir poetry \
    && poetry install --only main

COPY . .

# По умолчанию поднимается API Router; команды остальных сервисов
# заданы в docker-compose.yml (dlp-stub, worker).
CMD ["uvicorn", "app.api.asgi:app", "--host", "0.0.0.0", "--port", "8000"]
