# Router

Сервис LLM Gateway: принимает запрос ЛК, проверяет текст в DLP, хранит статус и
результат. Вызов модели, выбор модели, бюджет и события в текущий объём не входят.

## Что внутри

| Компонент | Что делает | Код |
|---|---|---|
| API Router | `POST /v1/requests`, `GET /v1/requests/{request_id}`, лимиты и повторы | `app/api/` |
| Воркер | Забирает `request_id` из очереди, отправляет один пакет в DLP, сохраняет `stage=ready_for_model` или итог | `app/worker/` |
| Клиент DLP | `POST /interop/v1/check`, опрос `GET /interop/v1/check/{request_id}`, Bearer, дедлайн 20 с | `app/worker/dlp_client.py` |
| Сборка пакета | Один пакет фрагментов; сейчас только новое сообщение | `app/worker/dlp_package.py` |
| Заглушка DLP | interop K2 1.0.0, режимы `allow/mask/fail/hang/unavailable` | `dlp_stub/` |

## Запуск

```bash
docker compose up -d --build
docker compose ps
curl http://localhost:8000/health/live
curl http://localhost:8000/health/ready
curl http://localhost:8001/health/ready
```

`/health/live` проверяет только процесс. `/health/ready` проверяет Redis и
`GET /health/ready` DLP. Старые `/healthz` и `/readyz` оставлены синонимами
`/health/live` и `/health/ready`; они удаляются при консолидации.

### Демо-запрос

Пока в API остаётся временный заголовок `X-User-Id` (см. «Осознанные отступления»).
Используйте синтетический UUID4 и синтетический телефон.

```bash
REQUEST_ID=$(python -c 'import uuid; print(uuid.uuid4())')
curl -s -X POST http://localhost:8000/v1/requests \
  -H "Content-Type: application/json" \
  -H "X-User-Id: user-1" \
  -d "{\"request_id\":\"$REQUEST_ID\",\"chat_id\":\"chat-demo-001\",\"text\":\"Позвони по номеру +7 900 000-00-00\",\"context\":[],\"attachments\":[],\"model_preference\":{\"mode\":\"auto\"},\"allowed_model_ids\":[\"demo-model\"]}"
curl -s -H "X-User-Id: user-1" "http://localhost:8000/v1/requests/$REQUEST_ID"
docker compose exec redis redis-cli GET "router:req:$REQUEST_ID"
```

После этапа DLP запись остаётся `pending` со `stage=ready_for_model`, а телефон в
поле `text` заменён на `<PHONE_1>`. Модель не вызывается.

## Запуск без Docker

Нужны Python 3.12, Poetry и Redis.

```bash
poetry install
poetry run uvicorn app.api.asgi:app --port 8000
poetry run uvicorn dlp_stub.asgi:app --port 8001
poetry run python -m app.worker.main
```

## Проверки

```bash
poetry run ruff check app dlp_stub tests
poetry run mypy app dlp_stub
poetry run pytest -q
```

Live-набор клиента DLP запускается по заглушке так:

```bash
DLP_BASE_URL=http://localhost:8001 DLP_TOKEN=local-dlp-token poetry run pytest -q tests/test_dlp_live.py
```

Матрица режимов заглушки в этом файле поднимает локальный HTTP-сервер сама.
Тесты с `DLP_BASE_URL`/`DLP_TOKEN` пропускаются, если эти переменные не заданы;
без правки кода они же запускаются на выбранной реальной DLP.

Интеграционный тест с настоящим Redis запускается при заданном `REDIS_TEST_URL`:

```bash
docker run --rm -d -p 6379:6379 redis:7-alpine
REDIS_TEST_URL=redis://localhost:6379/15 poetry run pytest -q tests/test_integration_redis.py
```

Без `REDIS_TEST_URL` интеграционный тест пропускается; unit-тесты работают на
подделке Redis и подменённых HTTP-ответах.

## Настройки

Все значения читаются из окружения; пример — `.env.example`.

| Переменная | По умолчанию | Назначение |
|---|---:|---|
| `MAX_BODY_BYTES` | 524288 | Тело JSON, превышение → 413 |
| `MAX_TEXT_BYTES` | 65536 | Новое сообщение + история + файлы, байт UTF-8 |
| `MAX_CONTEXT_MESSAGES` | 20 | Сообщения истории, превышение → 422 |
| `MAX_ATTACHMENTS` | 4 | Файлы, превышение → 422 |
| `MAX_QUEUE_LENGTH` | 100 | Длина очереди, превышение → 429 |
| `QUEUE_WAIT_TIMEOUT_S` | 30 | Ожидание в очереди, больше → `failed` `TIMEOUT` |
| `OPERATION_DEADLINE_S` | 180 | Общий срок операции, больше → `failed` `TIMEOUT` |
| `RESULT_TTL_S` | 600 | Хранение результата после завершения |
| `REPLAY_TTL_S` | 86400 | Защита от повторов по отпечатку |
| `REQUEST_RAW_TTL_S` | 600 | Снимок запроса до завершения |
| `ROUTER_HMAC_KEY` | локальный синтетический | Ключ HMAC-отпечатка |
| `DLP_BASE_URL` | `http://localhost:8001` | Адрес DLP |
| `DLP_TOKEN` | локальный синтетический | Bearer-токен DLP |
| `DLP_VERIFY` | `true` | Проверка TLS-сертификата DLP |
| `DLP_CA_FILE` | пусто | Путь к CA-файлу DLP |
| `DLP_TASK_DEADLINE_S` | 20 | Дедлайн проверки от POST |
| `DLP_POLL_START_S` / `DLP_POLL_MAX_S` | 0.25 / 1.0 | Рост паузы опроса |
| `DLP_POLL_JITTER` | 0.2 | Доля случайного сдвига паузы |
| `DLP_HTTP_TIMEOUT_S` | 5 | Таймаут одного HTTP-вызова |
| `DLP_STUB_MODE` | `mask` | Режим заглушки DLP |

## Ошибки приёма

Формат: `{"error": {"code": "...", "message": "..."}}`. Тексты фиксированные,
исходный ввод не возвращается.

| HTTP | Код | Когда |
|---|---|---|
| 400 | `INVALID_REQUEST` | JSON не разобран |
| 401 | `UNAUTHORIZED` | Нет или некорректен `X-User-Id` |
| 404 | `NOT_FOUND` | Операции нет или она чужая |
| 409 | `CONFLICT` | Тот же `request_id`, другое содержимое |
| 410 | `RESULT_EXPIRED` | Результат удалён, отпечаток ещё жив |
| 413 | `REQUEST_TOO_LARGE` | Тело или текст больше лимита |
| 422 | `INVALID_REQUEST` / `MODEL_FORBIDDEN` | Поля или required-модель |
| 429 | `QUEUE_FULL` | Очередь заполнена |
| 503 | `SERVICE_UNAVAILABLE` | Redis или DLP не готовы |

Повтор проверяется раньше очереди и готовности. Для повтора возвращается 200 с
текущим состоянием; чужой пользователь получает 404 без сравнения содержимого.
Результат хранится `RESULT_TTL_S`, отпечаток — `REPLAY_TTL_S`.

## Этап DLP

- `POST /interop/v1/check`: 200 `done` сразу или 202 `pending`.
- `GET /interop/v1/check/{request_id}`: 200 `pending`, `done` или `failed`.
  `pending` при опросе приходит с HTTP 200.
- Опрос: старт 250 мс, рост до 1 с, случайный сдвиг; дедлайн 20 с от POST.
- `allow`/`mask`: текст из ответа DLP, `stage=ready_for_model`, `dlp_expires_at`
  сохраняется в записи.
- `block` с пустым списком: `blocked`, `DLP_POLICY`.
- Ошибка DLP: `failed` с `DLP_UNAVAILABLE`, `DLP_INVALID_RESPONSE`,
  `DLP_TIMEOUT` или `DLP_EXPIRED`.
- 401/403/404/409/413/5xx и `status=failed` дают `DLP_UNAVAILABLE`; 410 и
  истёкший `expires_at` — `DLP_EXPIRED`; 5xx и 410 не повторяются.
- HTTP-клиент DLP создан с `retries=0`; вторая DLP не подставляется.

Заглушка: `POST /interop/v1/check`, `GET /interop/v1/check/{request_id}`,
`GET /health/ready`; Bearer-токен из `DLP_TOKEN`. Режим `block` удалён;
blocked-операция проверяется подменой ответа в тестах.

## Осознанные отступления и границы

- **Заголовки K1.** В этом диалоге оставлен `X-User-Id`: `Authorization: Bearer`
  и `X-Actor-Id` из K1 0.5.0 не вводились. Поэтому 403 по правам метода сейчас
  не реализуется; 401 возвращается при отсутствии/некорректности `X-User-Id`.
- **`expires_at` в K1.** Схема ROUTING не содержит поле в ответах `done`/`failed`,
  поэтому оно не добавлено. Срок результата хранится внутри записи и даёт 410
  после истечения.
- **Коды DLP за 401/403.** По решению по карточке №251 приоритет у ROUTING:
  оба HTTP-кода дают `DLP_UNAVAILABLE`. В `DLP_K2_ANSWERS.md` для них указаны
  `DLP_AUTH`/`DLP_FORBIDDEN`, но эти коды не входят в контракт и до его
  изменения не внедряются.
- Очередь остаётся списком Redis (`LPUSH`/`BRPOP`); Streams, поколения
  обработчика и `XACK` не вводились. Модель, `dispatching`, бюджет, события и
  `/v1/models` не реализованы.
- История и файлы в пакет DLP пока не входят: по заданию в спринте 2 отправляется
  только новое сообщение. Сборка вынесена в `dlp_package.py`.
- Карта замен DLP больше не используется: interop K2 возвращает готовый текст.
  Исходный текст очищается при завершении операции.
- Выбранный адрес DLP в запись операции не сохраняется: в настройках один адрес.

## Подключение реальной DLP

Перед включением инстанса DLP сверить с командой DLP:

- [ ] адрес инстанса DLP, прописанный в `DLP_BASE_URL`;
- [ ] `GET /health/ready` выбранного инстанса отвечает `200`;
- [ ] Bearer-токен инстанса, который по `DLP_K2_ANSWERS.md` выдаёт Router,
  и `DLP_TOKEN` в настройках соответствует именно этому инстансу;
- [ ] сетевой доступ от Router к DLP по HTTPS на порт 443;
- [ ] сертификат DLP: если он самоподписанный, заданы `DLP_CA_FILE` и
  `DLP_VERIFY=true`;
- [ ] версия сборки Router, с которой выполняется подключение;
- [ ] перечень типов данных, которые ловит DLP.

Токены инстансов DLP разные для DLP 1 и DLP 2. Хранить их только в `.env` или
секретах окружения, не в git. Порядок передачи токена команде DLP согласовать
отдельно. Реальные данные и реальный провайдер до приёмки безопасности не
используются.

## Модельный этап (переходное состояние после слияния)

В ветке xdh реализованы слои по архитектурной базе 0.5: `app/domain` (модели, политика
маршрутизации, security gate), `app/application` (processor, порты), `app/infrastructure`
(адаптер-заглушка mock_provider, adapter_factory), `app/workers`, отдельная сборка
`app/main.py` и роуты `/v1/models` (`app/api/v1/routes.py`). До консолидации этот каркас
лежит рядом с рабочим контуром `app/api` + `app/worker` и НЕ используется docker-compose.
Подключение модельного этапа в рабочий контур — задача 8 спринта 2. Объединение двух
каркасов в одно приложение — консолидация в начале спринта 3. Описание правил выбора
модели: docs/BOOKSTACK_MODEL_SELECTION_276.md, демо-сценарий: docs/DEMO_SCENARIO_277.md.
