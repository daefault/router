# Router (LLM Gateway 0.5)

Сервис Router для **Спринтов 1–2 (веха M2)**: принимает запросы от ЛК по API K1, проверяет новое сообщение в заглушке DLP, вызывает одну настроенную модель через адаптер-заглушку K3 (`0.4.0`) и отдаёт готовый ответ.

> **Границы этого среза:** полный выбор модели (`auto`), история и вложения, системный промпт, учёт бюджета, события K4, запасная модель и интеграция с реальными Redis/DLP/ЛК запланированы на Спринты 3–4.

---

## Быстрый старт

Требуется **Python 3.12+**.

### 1. Подготовить настройки и запустить сервер

```powershell
cd "D:\4 kurs\Tuitp\router"
Copy-Item .env.example .env
$env:PYTHONPATH = (Get-Location).Path
uvicorn app.main:app --host 127.0.0.1 --port 8080
```

### 2. Запустить автотесты

```powershell
$env:PYTHONPATH = "D:\4 kurs\Tuitp\router"
python -m unittest discover -s "D:\4 kurs\Tuitp\router\tests" -v
```

---

## Основные методы API

Для методов `/v1/...` обязательны заголовки `Authorization: Bearer <токен>` и `X-Actor-Id`.

| Метод | Назначение |
| :--- | :--- |
| `POST /v1/requests` | Принять запрос (`202 pending`) или вернуть состояние при повторе (`200`) |
| `GET /v1/requests/{request_id}` | Получить текущий статус или итоговый ответ (`done`, `blocked`, `failed`) |
| `GET /v1/models` | Каталог настроенных моделей с признаком `available` |
| `GET /health/live` | Проверка, что процесс запущен (без токена) |
| `GET /health/ready` | Проверка готовности зависимостей (без токена) |

---

## Как подключить второй адаптер модели (задача 5)

Менять код ядра не нужно:

1. Добавьте модуль с фабрикой `create_adapter(settings, catalog, logger) -> ProviderAdapter`.
2. Укажите его в `.env`:

```env
ROUTER_PROVIDER_ID=second
ROUTER_PROVIDER_ADAPTER=app.infrastructure.second:create_adapter
ROUTER_MODELS_CONFIG=/path/to/models.json
```

---

## Структура проекта

| Папка / файл | Что внутри |
| :--- | :--- |
| `app/main.py` | Сборка FastAPI, `lifespan` и запуск фонового воркера |
| `app/api/v1/routes.py` | HTTP-эндпоинты K1, авторизация, лимиты и защита от повторов |
| `app/domain/` | Чистая логика без фреймворков: типы K3, проверка DLP, отбор модели |
| `app/application/` | Порты (`ports.py`) и обработчик одного запроса (`processor.py`) |
| `app/infrastructure/` | Заглушка модели K3, фабрика адаптеров, заглушка DLP, память/очередь |
| `app/core/` | Настройки из env, коды ошибок и безопасный JSON-логгер |
| `app/workers/` | Воркер, забирающий задачи из очереди |
| `tests/` | Тесты адаптера, воркера и сквозного пути K1 (17 тестов) |
