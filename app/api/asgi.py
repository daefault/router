"""Точка входа uvicorn для API Router (без параметров: настройки из окружения)."""
from .main import create_app

app = create_app()
