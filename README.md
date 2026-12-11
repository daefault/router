# Router - сервис маршрутизации (команда Router, проект "Корпоративный LLM-шлюз")

Репозиторий спринта S1. Исполнитель задач 1, 3, 7, 10 - Денисов (история RT02,
пакет ИСР 4.1, эпик EP-04 в OpenProject). Основа: `Router_contracts 0.2`
(K1 черновик, K2 v1.1.0 утверждён, K3 черновик), `Router_sprint1` и
`RFC-K2-001` (BookStack).

## Что внутри

| Компонент | Что делает | Код |
|---|---|---|
| API Router (FastAPI) | Минимальный каркас K1: `POST /v1/requests` (202, очередь Redis), `GET /v1/requests/{id}`, health/ready, лимиты 413/429 | `app/api/` |
| Воркер | Берёт request_id из очереди Redis, отправляет текст в DLP, опрашивает статус, обрабатывает ошибки | `app/worker/` |
| Клиент DLP | HTTP-клиент по K2 v1.1.0: создание задачи, опрос, трансляция ошибок. Адрес DLP - в настройках | `app/worker/dlp_client.py` |
| Заглушка DLP | Отвечает по K2 v1.1.0: `POST /v1/mask`, `GET /v1/mask/{task_id}`, вердикты allow/mask/block, ошибки 400/404/409/410/413/415/422/503 | `dlp_stub/` |

Заглушка модели (K3) в этот репозиторий **не входит**: этап модели - задача 9
спринта (Ходаков). После вердиктов allow/mask запрос остаётся в статусе
`pending` в состоянии `ready_for_model` (замаскированные сообщения сохранены,
карта замен - в отдельном ключе Redis). Задача 9 подключается к полю
`stage=ready_for_model` и ключу `router:req:{id}:map`.

## Запуск (docker compose)

```bash
docker compose up --build          # поднимает redis, api, worker, dlp-stub
```

Проверка, что сервис жив (задача 1):

```bash
docker compose ps                  # все сервисы healthy
curl http://localhost:8000/healthz # {"status":"ok"} - API Router
curl http://localhost:8001/healthz # {"status":"ok"} - заглушка DLP
curl http://localhost:8000/readyz  # {"status":"ready"} - Redis доступен
```

Демо-прогон запроса (сквозной, на вердикте mask):

```bash
curl -s -X POST http://localhost:8000/v1/requests \
  -H "Content-Type: application/json" \
  -d '{"request_id":"req-0001","chat_id":"chat-42","text":"Позвони Иван Петров по телефону +7 912 345 67 89"}'
# {"request_id":"req-0001","status":"pending"}
sleep 3
curl -s http://localhost:8000/v1/requests/req-0001
# {"request_id":"req-0001","status":"pending"} - этап DLP пройден (verdict=mask),
# готов к этапу модели (в S1 модель не вызывается, задача 9)
```

Сценарий block: поднять заглушку в режиме `DLP_STUB_MODE=block`
(`docker compose up dlp-stub` с изменённой переменной) - запрос завершится
`{"status":"blocked","reason_code":"DLP_POLICY"}`.

Сценарий сбоя DLP: режим `DLP_STUB_MODE=unavailable` (503) или остановить
сервис `docker compose stop dlp-stub` - запрос завершится `failed` с кодом
`DLP_UNAVAILABLE`, модель не вызывается (этап модели ещё не подключён).

## Запуск без docker

Нужен Python 3.12+, Poetry и Redis:

```bash
poetry install                                     # зависимости из poetry.lock
poetry run uvicorn app.api.asgi:app --port 8000    # API Router
poetry run uvicorn dlp_stub.asgi:app --port 8001   # заглушка DLP
poetry run python -m app.worker.main               # воркер (нужен Redis по REDIS_URL)
```

## Что где выполнено (прослеживаемость по задачам спринта)

### Задача 1. Репозиторий и каркас сервиса (4 ч, срок 04.12)

| Требование задачи | Что сделано | Где |
|---|---|---|
| Git-репозиторий | Инициализирован, история коммитов по задачам спринта | этот репозиторий |
| README с инструкцией запуска | Этот файл: запуск, проверка живости, переменные, демо-сценарии | `README.md` |
| docker-compose с FastAPI и Redis | Сервисы: `api` (FastAPI), `redis` (Redis 7), `worker`, `dlp-stub`, healthchecks | `docker-compose.yml`, `Dockerfile` |
| Проверка что сервис жив | `GET /healthz` на API и заглушке DLP, `GET /readyz` с проверкой Redis; healthchecks в compose | `app/api/main.py`, `dlp_stub/main.py` |
| Черновик DoD | Не копируется: DoD уже утверждён как черновик команды - раздел "Черновик DoD команды" на странице BookStack "Router. Спринт 1: разбор задач, приёмка пакета и заявка на ВМ" (ссылка будет добавлена после публикации страницы; в `Router_backlog 0.2` тот же DoD в "Правилах планирования") | ссылка, не текст |

### Задача 3. Заглушка DLP (4 ч, срок 07.12, после задачи 1)

| Требование задачи | Что сделано | Где |
|---|---|---|
| Создание задачи | `POST /v1/mask` -> 202 `{"task_id","status":"pending"}`; повтор того же task_id с тем же текстом -> 200 текущее состояние (кандидат RFC-K2-001); с другим текстом -> 409 | `dlp_stub/main.py` |
| Опрос статуса | `GET /v1/mask/{task_id}` -> pending/done/failed; 404 TASK_NOT_FOUND; 410 TASK_EXPIRED после истечения TTL результата (30 мин по K2), tombstone, потом 404 | `dlp_stub/store.py` |
| Вердикты allow, mask, block | allow: текст как есть; mask: токены `{{DLP_TYPE_NNN_RND}}` + карта замен + счётчики инцидента; block: `block_reason_code=DLP_POLICY` | `dlp_stub/detector.py`, `dlp_stub/store.py` |
| Ошибки 409, 410, 503 | 409 TASK_ID_CONFLICT, 410 TASK_EXPIRED, 503 DLP_UNAVAILABLE (режим `unavailable`); также 400/413/415/422 из таблицы K2 | `dlp_stub/main.py` |
| Токены K2 | Формат `{{DLP_<ТИП>_<НОМЕР>_<СЛУЧАЙНАЯ ЧАСТЬ>}}`, случайная часть CSPRNG, одинаковый значение+тип внутри задачи -> один токен, разные задачи -> разные токены | `dlp_stub/detector.py` |
| Текст не в логах | Логируются только task_id и статус | `dlp_stub/main.py` |

### Задача 7. Клиент DLP в воркере (6 ч, срок 09.12, после задач 3 и 5)

| Требование задачи | Что сделано | Где |
|---|---|---|
| Воркер берёт задачу из Redis | Цикл `BRPOP router:queue`, пропуск записей не в pending | `app/worker/main.py`, `pipeline.py::process_request` |
| Отправляет текст в DLP | `POST /v1/mask`, task_id = `{request_id}-m{i}` на каждое сообщение (история + новое; предложение Router из Router_contracts 0.2, не утверждено - замечание 5 спринта) | `app/worker/pipeline.py` |
| Опрашивает статус | `GET /v1/mask/{task_id}` циклом до done/failed или дедлайна | `pipeline.py::_poll_until_terminal` |
| Обрабатывает ошибки | По таблице "Что Router делает с ответом DLP": block -> запрос blocked; failed -> failed; HTTP-ошибка/нет ответа/410/409 -> failed (черновые коды см. ниже); карта замен - в отдельный ключ, не в K1 и не в логи | `pipeline.py`, `dlp_client.py` |
| Адрес DLP в настройках | `DLP_BASE_URL` в настройках/env, переключение DLP 1 / DLP 2 без изменения кода | `app/config.py`, `.env.example` |

### Задача 10. Лимиты и таймауты (4 ч, срок 10.12, после задачи 7)

| Требование задачи | Что сделано | Где |
|---|---|---|
| Большой запрос даёт 413 | Проверка суммы байтов UTF-8 текста + истории против `MAX_TEXT_BYTES` -> 413 `REQUEST_TOO_LARGE` | `app/api/main.py` |
| Переполненная очередь 429 | `LLEN` очереди против `MAX_QUEUE_LENGTH` -> 429 `QUEUE_FULL` | `app/api/main.py` |
| Зависшая задача -> failed с кодом TIMEOUT | Опрос DLP до дедлайна `DLP_TASK_DEADLINE_S`; если конечного статуса нет - запрос завершается `failed` c `error.code=TIMEOUT`, модель не вызывается | `pipeline.py::_poll_until_terminal` |

## Черновые коды failed (K1)

Список кодов K1 не утверждён (Router_contracts 0.2: "Коды в примерах
условные, список кодов ещё не утверждён"). Пока используются черновые коды -
утверждает Мальцев с архитектором:

| Код | Когда |
|---|---|
| `TIMEOUT` | Задача DLP не выдала конечный результат до дедлайна (задача 10) |
| `DLP_UNAVAILABLE` | Соединение не установлено, таймаут HTTP, 503 DLP_UNAVAILABLE |
| `DLP_TASK_EXPIRED` | 410 - результат задачи уже удалён |
| `DLP_TASK_CONFLICT` | 409 - одинаковый task_id с другим текстом (ошибка в самом Router) |
| `DLP_TASK_NOT_FOUND` | 404 - задача потеряна |
| `DLP_FAILED` | DLP вернула `status=failed` (код ошибки DLP - в message) |
| `DLP_ERROR` | Прочие 4xx/5xx или некорректный payload DLP |
| `REQUEST_TOO_LARGE` / `QUEUE_FULL` / `REQUEST_ID_CONFLICT` / `REQUEST_NOT_FOUND` | Черновые коды HTTP-ошибок API (413/429/409/404) |

## Переменные окружения

Полный список с пометками "НА УТВЕРЖДЕНИЕ" - в `.env.example`. Ключевые:

| Переменная | По умолчанию | Что это |
|---|---|---|
| `MAX_TEXT_BYTES` | 65560 | Лимит 413 (кандидат RFC-K2-001; утвердить с архитектором) |
| `MAX_QUEUE_LENGTH` | 100 | Лимит 429 (утвердить с архитектором) |
| `DLP_TASK_DEADLINE_S` | 30 | Дедлайн задачи DLP -> TIMEOUT (кандидат RFC-K2-001) |
| `DLP_POLL_INTERVAL_S` | 0.5 | Интервал опроса статуса DLP |
| `DLP_HTTP_TIMEOUT_S` | 5 | Таймаут HTTP-вызова DLP |
| `DLP_BASE_URL` | http://localhost:8001 | Адрес DLP (переключение DLP 1/DLP 2 без изменения кода) |
| `REQUEST_RAW_TTL_S` / `RESULT_TTL_S` / `MAP_TTL_S` | 600 | TTL хранения (DATA_OWNERSHIP: raw <= 10 мин, результат 10 мин после terminal) |
| `DLP_STUB_MODE` | mask | Режим заглушки DLP: allow/mask/block/fail/hang/unavailable |
| `DLP_RESULT_TTL_S` | 1800 | Хранение результата DLP после done (30 минут по K2) |

## Границы S1 (что осознанно не сделано)

| Что | Когда по плану | Почему |
|---|---|---|
| Вызов модели из воркера | Задача 9 (Ходаков, 10.12) | После allow/mask запрос в `ready_for_model`; задача 9 подключает K3 |
| Повтор без дубля, чужой запрос -> 404 | Задача 8 (Мальцев) | Здесь минимальная защита: тот же request_id + тот же текст -> 202 существующая операция; другой текст -> 409 |
| Полная проверка полей и авторизация | Задача 5 (Мальцев) / способ не выбран | Здесь временный служебный заголовок `X-User-Id` (предложение Router на S1) |
| HTTPS между Router и DLP | S2 | На локальном стенде HTTP (Router_sprint1) |
| Повторы вызовов | Не утверждено (замечание 6) | В S1 без повторов: POST K2 идемпотентен по task_id, повторный вызов возвращает текущее состояние |
| Автотесты и проверка логов | Задача 12 (Ходаков, 11.12) | Критерий 6 пакета 4.1 ("в логах нет текста пользователя") проверяется автотестом задачи 12; в объём задач 1, 3, 7, 10 не входят |

## Ограничения и пометки

- Детекторы заглушки DLP синтетические (regex), только для стенда -
  настоящие распознавания делают команды DLP 1 (Шестаков) и DLP 2 (Бородина).
- Данные только синтетические (INTERFACE_MAP: "Mock only synthetic").
- В архитектурных страницах 0.4/0.5 K2 описан как "Interop batch"
  (ADR-030, K2 Interop 1.0.0 DRAFT), но S1 и RFC-K2-001 требуют работать по
  оригиналу K2 v1.1.0 до согласования профиля - здесь реализован оригинал.
- В `api/main.py` обработчик ошибок валидации не возвращает значения полей -
  секреты в тексте ошибок запрещены (правило K1).

## Открытые вопросы (из Router_contracts 0.2, влияющие на этот код)

| Кто | Что решить | Где в коде заложено |
|---|---|---|
| Мальцев и архитектор | Лимиты, таймауты, число повторов, время хранения | Все в настройках (`.env.example`) |
| Архитектор и обе DLP | Какой код у повторного запроса, сколько хранятся pending/failed | Повтор -> 200 (кандидат RFC-K2-001), tombstone настраивается |
| Архитектор | Как проверять историю диалога (замечание 5 спринта) | Реализовано предложение Router: задача на сообщение |
