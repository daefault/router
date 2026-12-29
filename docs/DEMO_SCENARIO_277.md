# Сценарий демо Спринта 2 / вехи M2

> **Задача:** №15 (`EP-04`) · **Владелец:** Ходаков

## Что показываем на демо

На заглушках DLP и модели проверяем пять вещей:

1. Сервис жив, готов к работе и отдаёт каталог моделей, включая недоступную (`available: false`).
2. Запрос проходит путь от приёма до ответа, а в модель и ответ попадают только замены (`<PHONE_1>`, `<EMAIL_1>`), без исходных данных.
3. Повтор того же запроса возвращает готовый результат (`200`) и не вызывает модель второй раз.
4. Запрос с другой моделью (отличной от настроенной в Спринте 2) получает отказ без вызова модели.
5. При блокировке DLP (`block`) модель не вызывается ни разу.

---

## Подготовка

### 1. Прогнать автотесты

```powershell
poetry run pytest -q
```

Ожидаемо: ошибок нет. Тесты с пометкой `xfailed` это известные замечания из `REVIEW_SPRINT_1_2.md`.

### 2. Запустить сервис

Откройте **первое окно терминала**, поднимите Router вместе с воркером, двумя Redis и заглушкой DLP и оставьте в нём логи:

```powershell
docker compose up -d --build
docker compose logs -f api worker
```

Откройте **второе окно терминала** и один раз сохраните общие заголовки (синтетический токен и тестовый пользователь):

```powershell
$headers = @{
  Authorization  = "Bearer SYNTHETIC-K1-SERVICE-TOKEN"
  "X-Actor-Id"   = "user-demo"
  "Content-Type" = "application/json"
}
```

---

## Шаги демонстрации

### Шаг 1. Проверка готовности и каталога моделей

Показываем, что `/health/live` и `/health/ready` отвечают `ok`, а `GET /v1/models` возвращает все настроенные модели, в том числе отключённую `offline-model`.

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/health/live"
Invoke-RestMethod "http://127.0.0.1:8000/health/ready"
Invoke-RestMethod "http://127.0.0.1:8000/v1/models" -Headers $headers | ConvertTo-Json -Depth 4
```

**Что должно получиться:**
- оба health-метода вернут `{"status": "ok"}`;
- в списке моделей есть `demo-model` (`available: true`) и `offline-model` (`available: false`).

---

### Шаг 2. Запрос с маскированием и проверка повтора

Отправляем сообщение с телефоном и почтой, затем забираем результат и повторяем тот же `POST`.

```powershell
$id = [guid]::NewGuid().ToString()
$body = @{
  request_id        = $id
  chat_id           = "chat-demo"
  text              = "Позвони на +7 900 111-22-33, почта test@example.invalid"
  model_preference  = @{ mode = "required"; model_id = "demo-model" }
  allowed_model_ids = @("demo-model")
} | ConvertTo-Json -Depth 5

# 1. Отправка нового запроса -> 202 pending
Invoke-RestMethod -Method Post "http://127.0.0.1:8000/v1/requests" -Headers $headers -Body $body

# 2. Получение готового ответа -> 200 done
Start-Sleep -Seconds 3
Invoke-RestMethod "http://127.0.0.1:8000/v1/requests/$id" -Headers $headers | ConvertTo-Json -Depth 4

# 3. Повтор того же POST -> сразу 200 done без второго вызова модели
Invoke-RestMethod -Method Post "http://127.0.0.1:8000/v1/requests" -Headers $headers -Body $body | ConvertTo-Json -Depth 4
```

**Что должно получиться:**
- статус `done`, в поле `answer` видны замены `<PHONE_1>` и `<EMAIL_1>`;
- исходных телефона и почты нет ни в ответе, ни в логах первого терминала;
- в логах первого терминала ровно одно событие `k3_mock_complete` для этого `request_id` (повторный `POST` не вызывает модель второй раз).

---

### Шаг 3. Отказ на другую модель в Спринте 2

Пробуем запросить `backup-model` вместо настроенной `demo-model`.

```powershell
$id2 = [guid]::NewGuid().ToString()
$body2 = @{
  request_id        = $id2
  chat_id           = "chat-demo"
  text              = "Привет"
  model_preference  = @{ mode = "required"; model_id = "backup-model" }
  allowed_model_ids = @("demo-model", "backup-model")
} | ConvertTo-Json -Depth 5

Invoke-RestMethod -Method Post "http://127.0.0.1:8000/v1/requests" -Headers $headers -Body $body2
Start-Sleep -Seconds 3
Invoke-RestMethod "http://127.0.0.1:8000/v1/requests/$id2" -Headers $headers | ConvertTo-Json -Depth 4
```

**Что должно получиться:**
- статус `failed`, код ошибки `MODEL_UNAVAILABLE`;
- в логах нет вызова `k3_mock_complete` (модель не вызывалась).

---

### Шаг 4. Блокировка DLP (`block`)

Перезапускаем заглушку DLP в режиме `block` и отправляем обычный текст.

> Режима `block` в `dlp_stub` пока нет, это замечание к #264. До исправления шаг показываем тестом:
> `poetry run pytest -q tests/test_dlp_live.py -k block`.

```powershell
$env:DLP_STUB_MODE = "block"; docker compose up -d dlp-stub
```

```powershell
$id3 = [guid]::NewGuid().ToString()
$body3 = @{
  request_id        = $id3
  chat_id           = "chat-demo"
  text              = "Обычный текст"
  allowed_model_ids = @("demo-model")
} | ConvertTo-Json -Depth 5

Invoke-RestMethod -Method Post "http://127.0.0.1:8000/v1/requests" -Headers $headers -Body $body3
Start-Sleep -Seconds 3
Invoke-RestMethod "http://127.0.0.1:8000/v1/requests/$id3" -Headers $headers | ConvertTo-Json -Depth 4
```

**Что должно получиться:**
- статус `blocked`, `reason_code: "DLP_POLICY"`;
- в логах нет вызова `k3_mock_complete` (при блокировке DLP модель не вызывается).
