"""Клиент DLP по контракту K2 v1.1.0 (задача 7).

Адрес DLP задаётся в настройках (DLP_BASE_URL) - переключение между DLP 1 и
DLP 2 без изменения кода (RT02, критерий приёмки 4).

Методы:
  create_task(task_id, text) -> POST /v1/mask (202 или 200 при повторе)
  get_task(task_id)          -> GET /v1/mask/{task_id} -> dict со status

Ошибки транспорта и HTTP транслируются в черновые коды failed для K1
(список кодов не утверждён - Router_contracts 0.2; финальную таблицу
утверждает Мальцев с архитектором):

  TIMEOUT             - дедлайн задачи истёк (генерирует pipeline)
  DLP_UNAVAILABLE     - соединение не установлено, таймаут HTTP, 503
  DLP_TASK_EXPIRED    - 410 (результат удалён)
  DLP_TASK_CONFLICT   - 409 (ошибка в самом Router)
  DLP_TASK_NOT_FOUND  - 404
  DLP_ERROR           - прочие 4xx/5xx, некорректный payload

В сообщения об ошибках не попадает ни текст пользователя, ни карта замен:
коды и HTTP-статус только.
"""
from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)

CODE_TIMEOUT = "TIMEOUT"
CODE_DLP_UNAVAILABLE = "DLP_UNAVAILABLE"
CODE_DLP_TASK_EXPIRED = "DLP_TASK_EXPIRED"
CODE_DLP_TASK_CONFLICT = "DLP_TASK_CONFLICT"
CODE_DLP_TASK_NOT_FOUND = "DLP_TASK_NOT_FOUND"
CODE_DLP_FAILED = "DLP_FAILED"
CODE_DLP_ERROR = "DLP_ERROR"

_STATUS_MAP = {
    404: CODE_DLP_TASK_NOT_FOUND,
    409: CODE_DLP_TASK_CONFLICT,
    410: CODE_DLP_TASK_EXPIRED,
    503: CODE_DLP_UNAVAILABLE,
}


class DlpClientError(Exception):
    def __init__(self, code: str, message: str, http_status: int | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.http_status = http_status


class DlpClient:
    def __init__(self, base_url: str, timeout_s: float = 5.0) -> None:
        self._client = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout_s)

    def close(self) -> None:
        self._client.close()

    def create_task(self, task_id: str, text: str) -> None:
        """POST /v1/mask: создание задачи проверки. 202 (или 200 при повторе) = ок."""
        try:
            resp = self._client.post("/v1/mask", json={"task_id": task_id, "text": text})
        except httpx.HTTPError as exc:
            raise DlpClientError(
                CODE_DLP_UNAVAILABLE, f"DLP transport error: {type(exc).__name__}"
            ) from exc
        if resp.status_code in (200, 202):
            return
        raise self._error_from_response(resp)

    def get_task(self, task_id: str) -> dict:
        """GET /v1/mask/{task_id}: опрос статуса.

        Возвращает dict со статусом pending | done | failed. Бросает
        DlpClientError на 4xx/5xx и некорректном payload.
        """
        try:
            resp = self._client.get(f"/v1/mask/{task_id}")
        except httpx.HTTPError as exc:
            raise DlpClientError(
                CODE_DLP_UNAVAILABLE, f"DLP transport error: {type(exc).__name__}"
            ) from exc
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError as exc:
                raise DlpClientError(CODE_DLP_ERROR, "DLP returned non-JSON payload", 200) from exc
            if not isinstance(data, dict) or "status" not in data:
                raise DlpClientError(CODE_DLP_ERROR, "DLP payload without status field", 200)
            return data
        raise self._error_from_response(resp)

    @staticmethod
    def _error_from_response(resp: httpx.Response) -> DlpClientError:
        code = _STATUS_MAP.get(resp.status_code, CODE_DLP_ERROR)
        dlp_code = None
        try:
            err = resp.json().get("error") or {}
            dlp_code = err.get("code")
        except ValueError:
            pass
        message = f"DLP HTTP {resp.status_code}" + (f" ({dlp_code})" if dlp_code else "")
        return DlpClientError(code, message, resp.status_code)
