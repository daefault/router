# Router

Сервис LLM Gateway: принимает запрос ЛК, проверяет весь контекст в DLP одним
пакетом, выбирает модель и возвращает результат. DLP и модель пока заменяют
заглушки, бюджета и событий ещё нет.

Что осталось поправить после спринтов 1-2: [docs/REVIEW_SPRINT_1_2.md](docs/REVIEW_SPRINT_1_2.md).

## Что внутри

| Компонент | Что делает | Код |
|---|---|---|
| API | Приём, лимиты, повторы, выдача результата, каталог, health | `app/main.py`, `app/api/v1/` |
| Воркер | Берёт задачу из очереди, ведёт до итога, забирает задачи упавших | `app/workers/` |
| Обработка запроса | DLP, выбор модели, один вызов адаптера | `app/application/processor.py` |
| Хранилище | Состояния и очередь в постоянном Redis, снимки и ответы во временном | `app/infrastructure/redis/` |
| Клиент DLP | `POST /interop/v1/check`, опрос, Bearer, срок 20 с | `app/infrastructure/dlp/` |
| Пакет и проверенный контекст | История, файлы и сообщение одним пакетом; в модель идёт только текст из ответа DLP | `app/domain/dlp_package.py`, `app/domain/dlp_context.py` |
| Сборка | Одни и те же зависимости для API и воркера | `app/container.py`, `app/core/config.py` |
| Заглушка DLP | K2 1.0.0 по HTTP, режимы `allow/mask/fail/hang/unavailable` | `dlp_stub/` |
| Заглушка модели | Один настроенный `demo-model`, запоминает полученные запросы | `app/infrastructure/mock_provider.py` |

## Как проходит запрос

1. API проверяет токен, размеры и поля, считает отпечаток и смотрит, не было ли такого
   `request_id`. Повтор получает прежнее состояние, новый запрос идёт дальше.
2. Снимок запроса ложится во временный Redis. Затем одним скриптом в постоянном Redis
   появляются состояние `queued` и задача в потоке `router:jobs:v1`. В задаче только
   `request_id`. ЛК получает 202.
3. Воркер берёт задачу в аренду (`running`), проверяет сроки и отправляет пакет в DLP.
4. Перед вызовом модели на диск пишется `dispatching`. С этого момента модель второй раз
   не вызывается ни при каком сбое.
5. Ответ сохраняется во временный Redis, затем одним скриптом пишутся итог и `XACK`.
   Только после этого ЛК видит операцию завершённой.

Если воркер упал, через `ROUTER_WORKER_LEASE_SECONDS` задачу забирает другой обработчик.
Из `running` он начинает заново. Из `dispatching` отдаёт сохранённый ответ, а если ответа
нет, завершает операцию с кодом `UNKNOWN_OUTCOME`. У каждой аренды свой номер поколения,
поэтому проснувшийся старый обработчик ничего записать не может.

| Где | Ключ | Что внутри | Срок |
|---|---|---|---|
| Временный Redis | `router:snapshot:<id>:<попытка>` | Снимок запроса | До завершения, не дольше 10 минут |
| Временный Redis | `router:answer:<id>:<поколение>` | Ответ модели | 10 минут |
| Постоянный Redis | `router:op:<id>` | Состояние, владелец, отпечаток, коды, расход. Текста нет | 24 часа |
| Постоянный Redis | `router:jobs:v1` | Очередь, группа `router-workers` | До `XACK` |

## Запуск

```bash
docker compose up -d --build
docker compose ps
curl http://localhost:8000/health/live
curl http://localhost:8000/health/ready
curl http://localhost:8001/health/ready
```

`/health/live` проверяет только процесс. `/health/ready` отвечает 200, когда доступны оба
Redis и DLP и настроен адаптер модели.

### Демо-запрос

API ждёт `Authorization: Bearer` и `X-Actor-Id` из K1. Используйте синтетический UUID4, телефон и почту.

```bash
REQUEST_ID=$(python -c 'import uuid; print(uuid.uuid4())')
curl -s -X POST http://localhost:8000/v1/requests \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer SYNTHETIC-K1-SERVICE-TOKEN" \
  -H "X-Actor-Id: user-1" \
  -d "{\"request_id\":\"$REQUEST_ID\",\"chat_id\":\"chat-demo-001\",\"text\":\"Сделай тон деловым\",\"context\":[{\"role\":\"user\",\"content\":\"Мой телефон +7 900 000-00-00\"}],\"attachments\":[{\"attachment_id\":\"att-1\",\"text\":\"Почта ivan@example.invalid\"}],\"model_preference\":{\"mode\":\"required\",\"model_id\":\"demo-model\"},\"allowed_model_ids\":[\"demo-model\"]}"
sleep 3
curl -s -H "Authorization: Bearer SYNTHETIC-K1-SERVICE-TOKEN" \
  -H "X-Actor-Id: user-1" "http://localhost:8000/v1/requests/$REQUEST_ID"
```

История, файл и новое сообщение уходят в DLP одним пакетом. В заглушку модели и в
ответ попадают только замены `<PHONE_1>` и `<EMAIL_1>`, исходных значений нет.

## Запуск без Docker

Нужны Python 3.12, Poetry, два Redis и заглушка DLP. Проще взять их из compose, а API и
воркер запустить руками. Порты Redis для этого нужно открыть у себя в
`docker-compose.override.yml`: 6379 для временного, 6381 для постоянного.

```bash
poetry install
poetry run uvicorn app.main:app --port 8000
poetry run python -m app.workers.main
```

## Запуск на машине с готовым Redis

`docker-compose.server.yml` поднимает API, воркер и заглушку DLP, а Redis берёт из сети
`router-infra`. Адреса с паролями, токены и ключ отпечатков лежат в `.env` рядом.

```bash
docker compose -f docker-compose.server.yml up -d --build
```

## Проверки

```bash
poetry run ruff check app dlp_stub tests
poetry run mypy app dlp_stub
poetry run pytest -q
```

Без дополнительных переменных тесты идут на хранилище в памяти. Проверки, которым нужны
настоящие сервисы, пропускаются, пока не заданы их адреса:

| Что проверяем | Переменные | Файл |
|---|---|---|
| Очередь, повторы, падение воркера на двух Redis | `REDIS_TEST_EPHEMERAL_URL`, `REDIS_TEST_DURABLE_URL` | `tests/test_operation_store.py` |
| Выбранная DLP тем же клиентом | `DLP_BASE_URL`, `DLP_TOKEN` | `tests/test_dlp_live.py` |
| Запущенный Router по HTTP, как ходит ЛК | `ROUTER_BASE_URL`, `ROUTER_K1_SERVICE_TOKEN` | `tests/test_live_router.py` |

```bash
docker compose up -d --build
ROUTER_BASE_URL=http://localhost:8000 poetry run pytest -q tests/test_live_router.py
DLP_BASE_URL=http://localhost:8001 DLP_TOKEN=local-dlp-token poetry run pytest -q tests/test_dlp_live.py
```

Тесты Redis пишут ключи под своим именем и удаляют их, поэтому их можно запускать и на
Redis с данными. `tests/test_review_remarks.py` содержит известные дефекты: они помечены
`xfail`, и метку снимает тот, кто исправил.

## Стенд

Стенд поднимает Router за nginx с TLS-терминацией, отдельные Redis для
временных данных и постоянного состояния, а также общий Redis событий с ACL.
Публикация событий в эту карточку не входит: готовятся доступ и права.

### Что делает человек

1. **ВМ и сеть.** Ubuntu Server 24.04, 4 CPU, 4 ГБ RAM, 50 ГБ диска. Открыты
   80/443 для входа ЛК и 6380 для общего Redis. Доступ к 6380 ограничьте
   сетью Router и администраторов. Установите Docker Engine и Compose plugin.
2. **Имена и сертификаты.** Имя Router должно разрешаться в адрес ВМ. Положите
   в каталог `infra/stand/certs` (имя каталога задаёт `STAND_TLS_DIR`):
   - `router.crt` и `router.key` — серверный сертификат для HTTPS, CN/SAN
     совпадает с именем Router; в `router.crt` включите цепочку CA;
   - `ca.crt`, `redis.crt`, `redis.key` — CA и серверный сертификат для
     локального общего Redis с TLS на 6380; SAN сертификата должен включать
     `redis-events` и `localhost`.
   Настоящие сертификаты и ключи в Git не хранятся.
3. **Учётные записи и секреты.** Скопируйте `.env.example` в `.env` и заполните
   `ROUTER_K1_SERVICE_TOKEN`, `ROUTER_HMAC_KEY`, `DLP_BASE_URL`, `DLP_TOKEN`,
   (при необходимости `DLP_CA_FILE`), `REDIS_EVENTS_URL`. Пароль в URL должен
   совпадать с паролем учётной записи Router в ACL.
4. **ACL общего Redis.** Для локального стенда скопируйте
   `infra/stand/redis/users.acl.example` в `infra/stand/redis/users.acl` и
   замените `CHANGE_ME`. Пароль можно хранить как SHA-256-хеш с префиксом `#`.
   Файл не коммитится. Владелец реального общего Redis переносит в свой ACL
   запись `user router ...` (и при необходимости `user default off`), не
   заменяя остальных пользователей.
5. **DLP.** Отдельного сервиса DLP в этом compose нет. API и воркер ходят по адресу
   `DLP_BASE_URL` с токеном `DLP_TOKEN`. Пока DLP недоступна, `/health/ready` отвечает
   503 и новые запросы не принимаются.

### Запуск

```bash
cp .env.example .env
# заполнить .env, положить сертификаты и users.acl

docker compose -f docker-compose.stand.yml up -d --build
docker compose -f docker-compose.stand.yml ps
curl -fsS https://<имя-router>/health/live
```

HTTPS-адрес: `https://<имя-router>/`. Ответ `{"status":"ok"}` на
`/health/live` подтверждает, что Router открывается через TLS-прокси.
`/health/ready` отвечает `200`, когда доступны оба Redis и DLP.

Остановка: `docker compose -f docker-compose.stand.yml down`. Тома
`redis-durable-data` и `redis-events-data` сохраняются; для их удаления
добавьте `-v`.

### Переменные стенда

| Переменная | Назначение |
|---|---|
| `REDIS_EPHEMERAL_URL` | Временный Redis: снимки и ответы, без записи на диск |
| `REDIS_DURABLE_URL` | Постоянный Redis: очередь, состояния, отпечатки |
| `REDIS_EVENTS_URL` | Общий Redis событий, TLS на 6380, учётная запись Router только `XADD` |
| `REDIS_EVENTS_CA_FILE` | CA для `scripts/check_redis_acl.sh` |
| `REDIS_EVENTS_ACL_FILE` | Путь к `users.acl` (по умолчанию `infra/stand/redis/users.acl`) |
| `STAND_TLS_DIR` | Каталог с сертификатами на хосте |
| `ROUTER_TLS_CERT_FILE`, `ROUTER_TLS_KEY_FILE` | Имена файлов сертификата и ключа nginx |
| `REDIS_EVENTS_TLS_CERT_FILE`, `REDIS_EVENTS_TLS_KEY_FILE`, `REDIS_EVENTS_TLS_CA_FILE` | Имена файлов TLS общего Redis |
| `ROUTER_K1_SERVICE_TOKEN`, `ROUTER_HMAC_KEY`, `DLP_BASE_URL`, `DLP_TOKEN`, `DLP_CA_FILE` | Секреты и адрес DLP |

Пути к сертификатам nginx берёт из переменных `TLS_CERT_PATH` и
`TLS_KEY_PATH`; compose подставляет их из `ROUTER_TLS_CERT_FILE` и
`ROUTER_TLS_KEY_FILE`. Остальные лимиты и таймауты описаны в `.env.example`.

### Проверка прав общего Redis

Скрипт подключается учётной записью Router, добавляет синтетическую запись
`XADD`, затем пытается выполнить `XREAD`, `XRANGE` и `XLEN`. Он печатает оба
результата и возвращает ненулевой код, если `XADD` не прошёл или чтение не
запрещено. Запись остаётся в потоке: запускайте скрипт на стенде или тесте, не
на рабочем потоке событий.

Для локального общего Redis из compose:

```bash
export REDIS_EVENTS_URL='rediss://router:<пароль>@localhost:6380/0'
export REDIS_EVENTS_CA_FILE=./infra/stand/certs/ca.crt
scripts/check_redis_acl.sh
```

Для реального общего Redis укажите его адрес и CA. Нужен `redis-cli` с
поддержкой TLS. Ожидаемый результат: `XADD: PASS`, отказ `NOPERM` для
`XREAD`/`XRANGE`/`XLEN`, `RESULT: PASS` и код возврата 0.

### Чек-лист приёмки карточки №24

- [ ] `https://<имя-router>/health/live` открывается по HTTPS и отвечает
      `{"status":"ok"}`; сертификат выдан на имя Router.
- [ ] `scripts/check_redis_acl.sh` под учётной записью Router печатает
      `XADD: PASS`.
- [ ] Попытки чтения потока (`XREAD`, `XRANGE`, `XLEN`) получают отказ
      `NOPERM`, скрипт печатает `RESULT: PASS`.
- [ ] Сертификаты, ключи, `.env` и `infra/stand/redis/users.acl` отсутствуют
      в Git и в образе.
- [ ] Для реального общего Redis его владелец применил ACL: Router разрешён
      только `XADD` в `gateway:events:v2`.

## Настройки

Все значения читаются из окружения; пример — `.env.example`.

| Переменная | По умолчанию | Назначение |
|---|---:|---|
| `MAX_BODY_BYTES` | 524288 | Тело JSON, превышение → 413 |
| `MAX_TEXT_BYTES` | 65536 | Новое сообщение + история + файлы, байт UTF-8 |
| `MAX_CONTEXT_MESSAGES` | 20 | Сообщения истории, превышение → 422 |
| `MAX_ATTACHMENTS` | 4 | Файлы, превышение → 422 |
| `MAX_QUEUE_LENGTH` | 100 | Сколько запросов ждёт обработчика, превышение → 429 |
| `QUEUE_WAIT_TIMEOUT_S` | 30 | Ожидание в очереди, больше → `failed` `TIMEOUT` |
| `OPERATION_DEADLINE_S` | 180 | Общий срок операции, больше → `failed` `TIMEOUT` |
| `RESULT_TTL_S` | 600 | Хранение результата после завершения |
| `REPLAY_TTL_S` | 86400 | Защита от повторов по отпечатку |
| `REQUEST_RAW_TTL_S` | 600 | Снимок запроса до завершения |
| `ROUTER_HMAC_KEY` | локальный синтетический | Ключ HMAC-отпечатка |
| `ROUTER_K1_SERVICE_TOKEN` | синтетический | Токен, с которым приходит ЛК |
| `REDIS_EPHEMERAL_URL` | `redis://localhost:6379/0` | Временный Redis |
| `REDIS_DURABLE_URL` | `redis://localhost:6381/0` | Постоянный Redis |
| `ROUTER_WORKER_CONCURRENCY` | 8 | Сколько задач процесс ведёт одновременно |
| `ROUTER_WORKER_LEASE_SECONDS` | 15 | Через сколько задачу упавшего воркера заберёт другой |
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
| 401 | `UNAUTHORIZED` | Нет или некорректен `Authorization` / `X-Actor-Id` |
| 404 | `NOT_FOUND` | Операции нет или она чужая |
| 409 | `CONFLICT` | Тот же `request_id`, другое содержимое |
| 410 | `RESULT_EXPIRED` | Результат удалён, отпечаток ещё жив |
| 413 | `PAYLOAD_TOO_LARGE` | Тело или текст больше лимита |
| 422 | `INVALID_REQUEST` / `MODEL_FORBIDDEN` | Поля или required-модель |
| 429 | `RATE_LIMITED` | Очередь заполнена |
| 503 | `SERVICE_UNAVAILABLE` | Redis или DLP не готовы |

Повтор проверяется раньше очереди и готовности. Для повтора возвращается 200 с
текущим состоянием; чужой пользователь получает 404 без сравнения содержимого.
Результат хранится `RESULT_TTL_S`, отпечаток — `REPLAY_TTL_S`.

## Этап DLP

- `POST /interop/v1/check`: 200 `done` сразу или 202 `pending`.
- `GET /interop/v1/check/{request_id}`: 200 `pending`, `done` или `failed`.
  `pending` при опросе приходит с HTTP 200.
- Опрос: старт 250 мс, рост до 1 с, случайный сдвиг; дедлайн 20 с от POST.
- `allow`/`mask`: в модель идёт текст из ответа DLP. Перед вызовом ещё раз проверяем
  `expires_at`.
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

- **`expires_at` в K1.** Схема ROUTING не содержит поле в ответах `done`/`failed`,
  поэтому оно не добавлено. Время завершения хранится в записи операции и даёт 410
  через 10 минут.
- **Коды DLP за 401/403.** По решению по карточке №251 приоритет у ROUTING:
  оба HTTP-кода дают `DLP_UNAVAILABLE`. В `DLP_K2_ANSWERS.md` для них указаны
  `DLP_AUTH`/`DLP_FORBIDDEN`, но эти коды не входят в контракт и до его
  изменения не внедряются.
- Бюджет, события K4 и выбор модели в `auto` ещё не внедрены, это задачи спринта 3.
- История, файлы и новое сообщение входят в пакет DLP на каждом ходе.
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

## Другие документы

- Правила выбора модели: [docs/BOOKSTACK_MODEL_SELECTION_276.md](docs/BOOKSTACK_MODEL_SELECTION_276.md)
- Сценарий демо: [docs/DEMO_SCENARIO_277.md](docs/DEMO_SCENARIO_277.md)
