FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

WORKDIR /srv

# Байт-код не пишем: файловая система контейнера может быть только для чтения.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    POETRY_VIRTUALENVS_CREATE=false \
    POETRY_NO_INTERACTION=1 \
    POETRY_NO_ANSI=1

COPY pyproject.toml poetry.lock ./
RUN pip install --no-cache-dir poetry \
    && poetry install --only main

COPY . .

RUN groupadd --system --gid 10001 router \
    && useradd --system --uid 10001 --gid router --no-create-home \
       --home-dir /nonexistent --shell /usr/sbin/nologin router

USER 10001:10001
EXPOSE 8000

# uvicorn (команда по умолчанию для api) обрабатывает SIGTERM штатно.
STOPSIGNAL SIGTERM

# По умолчанию поднимается API Router с модельным этапом; команды остальных
# сервисов заданы в docker-compose.yml.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
