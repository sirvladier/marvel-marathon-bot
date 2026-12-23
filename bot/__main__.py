from __future__ import annotations

import argparse
import getpass
import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import marathon as m, reports
from .config import (
    FILMS_PATH, ROOT, STATE_PATH, ConfigError, env, flag, get_chat_ids, get_operator_ids,
    get_token, load_dotenv,
)


def setup() -> int:
    """Спрашивает токен, пишет .env и (если есть gh) секрет BOT_TOKEN в GitHub."""
    token = getpass.getpass("Вставь токен от @BotFather (ввод скрыт) и нажми Enter: ").strip()
    if ":" not in token:
        print("Не похоже на токен бота.")
        return 1
    env_path = ROOT / ".env"
    lines = []
    if env_path.is_file():
        lines = [l for l in env_path.read_text(encoding="utf-8").splitlines() if not l.startswith("BOT_TOKEN=")]
    lines.insert(0, f"BOT_TOKEN={token}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env_path.chmod(0o600)
    print("✅ Записал в .env")
    try:
        result = subprocess.run(["gh", "secret", "set", "BOT_TOKEN"], input=token, text=True,
                                cwd=ROOT, capture_output=True)
        print("✅ Секрет BOT_TOKEN добавлен в GitHub" if result.returncode == 0
              else f"⚠️ gh secret set не сработал: {result.stderr.strip()}")
    except FileNotFoundError:
        print("⚠️ gh не установлен — добавь секрет BOT_TOKEN в GitHub вручную")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m bot", description="Бот марафона Marvel")
    parser.add_argument("--setup", action="store_true", help="сохранить токен в .env и секрет GitHub")
    parser.add_argument("--find-chat", action="store_true", help="узнать CHAT_ID")
    parser.add_argument("--update-ratings", action="store_true", help="обновить рейтинги и постеры")
    parser.add_argument("--dry-run", action="store_true", help="показать карточку следующего фильма")
    parser.add_argument("--max-minutes", type=float, help="через сколько минут завершить работу")
    parser.add_argument("--drop-pending-updates", action="store_true",
                        help="очистить очередь Telegram перед запуском")
    args = parser.parse_args(argv)

    load_dotenv(env("BOT_ENV_FILE") or ROOT / ".env")
    state_path = Path(env("BOT_STATE_PATH") or STATE_PATH)
    try:
        if env("BOT_STATE_PATH") and not state_path.is_file():
            raise ConfigError("Файл прогресса BOT_STATE_PATH отсутствует")
        if args.setup:
            return setup()
        if args.update_ratings:
            from .ratings import update_file
            print(f"Обновлено полей: {update_file(FILMS_PATH)}")
            return 0
        if args.dry_run:
            films, state = m.load_films(FILMS_PATH), m.State.load(state_path)
            today = datetime.now(ZoneInfo(env("TIMEZONE", "Europe/Moscow"))).date()
            film = m.next_film(films, state, today)
            print(m.film_card(films, state, film, today) if film else reports.end_of_queue_text(films, state))
            print("\n" + m.stats_text(films, state, today))
            return 0
        token = get_token()
        if args.find_chat:
            from .telegram import find_chat
            return find_chat(token)
        from .app import Bot
        bot = Bot(token, get_chat_ids(), FILMS_PATH, state_path,
                  tz=env("TIMEZONE", "Europe/Moscow"), git_persist=flag("GIT_PERSIST"),
                  operator_ids=get_operator_ids())
        if args.drop_pending_updates:
            bot.api("deleteWebhook", drop_pending_updates=True)
            print("Очередь Telegram очищена.", flush=True)
        def request_stop(signum, frame):
            bot.stopping = True

        signal.signal(signal.SIGTERM, request_stop)
        bot.run(max_seconds=args.max_minutes * 60 if args.max_minutes else None,
                heartbeat=Path(env("BOT_HEARTBEAT")) if env("BOT_HEARTBEAT") else None)
        return 0
    except ConfigError as exc:
        print(f"Ошибка настройки: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nОстановлено.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
