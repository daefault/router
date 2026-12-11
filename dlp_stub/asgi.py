"""Точка входа uvicorn для заглушки DLP (без параметров: настройки из окружения)."""
from .main import create_app

app = create_app()
