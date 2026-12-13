from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILMS_PATH = ROOT / "data" / "films.json"
STATE_PATH = ROOT / "data" / "state.json"


class ConfigError(RuntimeError):
    """Понятная ошибка в настройках, без стектрейса."""


def load_dotenv(path: str | Path = ROOT / ".env") -> None:
    """Читает .env, не перетирая уже заданные переменные окружения."""
    env_path = Path(path)
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, separator, value = line.partition("=")
        if not separator:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key.strip():
            os.environ.setdefault(key.strip(), value)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def get_token() -> str:
    token = env("BOT_TOKEN")
    if not token:
        raise ConfigError("не задан BOT_TOKEN. Запусти python3 -m bot --setup или впиши его в .env")
    if ":" not in token:
        raise ConfigError("BOT_TOKEN выглядит неправильно. Скопируй его целиком из @BotFather")
    return token


def get_chat_ids() -> set[int]:
    raw = env("CHAT_ID")
    if not raw:
        raise ConfigError("не задан CHAT_ID. Узнай его: python3 -m bot --find-chat")
    try:
        return {int(part) for part in raw.replace(" ", "").split(",") if part}
    except ValueError as exc:
        raise ConfigError(f"CHAT_ID должен быть числом или числами через запятую: {raw}") from exc


def get_operator_ids() -> set[int]:
    values = [value.strip() for value in env("OPERATOR_IDS").split(",") if value.strip()]
    if any(not value.isascii() or not value.isdecimal() or int(value) == 0 for value in values):
        raise ConfigError("OPERATOR_IDS должен содержать положительные Telegram ID через запятую")
    return {int(value) for value in values}


def flag(name: str) -> bool:
    return env(name).lower() in ("1", "true", "yes", "on")
