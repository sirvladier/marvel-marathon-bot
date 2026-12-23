"""Интерактивный бот: long polling, кнопки, отметки просмотренного."""

from __future__ import annotations

import hmac
import time
from datetime import date, datetime
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from . import marathon as m
from . import reports
from .delivery import DeliveryQueue
from .persist import PersistenceError, commit_and_push
from .telegram import TelegramError, call, get_updates

PAGE_SIZE = 8
COMMAND_INTERVAL = 10
PROGRESS_INTERVAL = 20
MENU_COMMANDS = {
    "🎬 Что смотрим": "/next",
    "📋 Список": "/list",
    "📊 Прогресс": "/stats",
    "↩️ Отменить": "/undo",
}
REPORTS = {
    "/top": reports.top_text,
    "/compare": reports.compare_text,
    "/history": reports.history_text,
    "/phases": reports.phases_text,
    "/summary": reports.summary_text,
}
COMMANDS = {
    "next": "Что смотрим дальше",
    "list": "Весь список и отметки",
    "stats": "Прогресс марафона",
    "top": "Рейтинг фильмов по нашим оценкам",
    "my": "Мои оценки в личном чате с ботом",
    "compare": "Сравнение с IMDb и Кинопоиском",
    "history": "Просмотры по датам",
    "forecast": "Прогноз окончания марафона",
    "phases": "Прогресс и оценки по фазам MCU",
    "summary": "Итоги марафона",
    "poll": "Повторить опрос для последнего фильма или по номеру",
    "undo": "Снять последнюю отметку",
    "order": "Порядок выхода или хронология",
    "help": "Как пользоваться ботом",
}

HELP = (
    "🦸 <b>Марафон Marvel</b>\n\n"
    "Я подсказываю, какой фильм смотреть следующим, и запоминаю, что вы уже посмотрели.\n\n"
    "Управление марафоном доступно владельцу бота. В опросах могут голосовать все.\n"
    "🎬 /next — следующий фильм: постер, оценки, синопсис\n"
    "📋 /list — весь список\n"
    "📊 /stats — прогресс и статистика\n"
    "🏆 /top — наш рейтинг · /compare — сравнение с IMDb и Кинопоиском\n"
    "🎟 /my — личные оценки каждого участника в чате с ботом\n"
    "🗓 /history — просмотры по датам · /forecast — прогноз финиша\n"
    "🎞 /phases — фазы MCU · /summary — итоги марафона\n"
    "🗳 /poll — новый опрос для последнего фильма. Для другого фильма укажи "
    "номер из текущего /list, например <code>/poll 3</code>.\n"
    "↩️ /undo — отменить просмотр · /order — сменить порядок\n\n"
    "Посмотрели фильм — жми «✅ Посмотрели» под карточкой, и я сразу пришлю следующий."
)


class Bot:
    def __init__(
        self,
        token: str,
        chat_ids: set[int],
        films_path: Path,
        state_path: Path,
        tz: str = "Europe/Moscow",
        git_persist: bool = False,
        operator_ids: set[int] | None = None,
    ):
        self.token = token
        self.chat_ids = chat_ids
        self.films_path = films_path
        self.state_path = state_path
        self.tz = ZoneInfo(tz)
        self.git_persist = git_persist
        self.operator_ids = frozenset(operator_ids or ())
        self.username = ""
        self.stopping = False
        self.last_action: dict[tuple[int, str], float] = {}
        self.delivery = DeliveryQueue(self)
        self._update_id: int | None = None

    def allow_action(self, chat_id: int, category: str, interval: int) -> bool:
        key = (chat_id, category)
        now = time.monotonic()
        previous = self.last_action.get(key)
        if previous is not None and now - previous < interval:
            return False
        self.last_action[key] = now
        return True

    # ---------- данные ----------

    def today(self) -> date:
        return datetime.now(self.tz).date()

    def films(self) -> list[dict]:
        return m.load_films(self.films_path)

    def state(self) -> m.State:
        return m.State.load(self.state_path)

    def save(self, state: m.State, message: str) -> None:
        if self._update_id is not None:
            state.remember(self._update_id)
        state.save(self.state_path)
        if self.git_persist and not commit_and_push(self.state_path, message):
            raise PersistenceError("Git не подтвердил запись. Обновление оставлено в очереди Telegram.")

    # ---------- отправка ----------

    def api(self, method: str, **params):
        return call(self.token, method, **params)

    def answer(self, query: dict, text: str | None = None) -> None:
        try:
            self.api("answerCallbackQuery", callback_query_id=query["id"], text=text)
        except TelegramError as exc:
            print(f"Не удалось подтвердить нажатие: {exc}", flush=True)

    def send(self, chat_id: int, text: str, markup: dict | None = None):
        if markup is None:
            markup = {"remove_keyboard": True}
        return self.api(
            "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
            reply_markup=markup, link_preview_options={"is_disabled": True},
        )

    @staticmethod
    def card_markup(film: dict) -> dict:
        return {"inline_keyboard": [
            [{"text": "✅ Посмотрели", "callback_data": f"w:{film['id']}"}],
            [{"text": "⏭ Пропустить", "callback_data": f"s:{film['id']}"},
             {"text": "📋 Список", "callback_data": "list"},
             {"text": "📊 Прогресс", "callback_data": "stats"}],
        ]}

    def send_card(self, chat_id: int, film: dict, header: str = "🍿 Смотрим дальше") -> None:
        films, state = self.films(), self.state()
        text = m.film_card(films, state, film, self.today(), header)
        markup = self.card_markup(film)
        if len(text) <= 1024:
            local = Path(__file__).resolve().parents[1] / "assets" / "posters" / f"{film['id']}.jpg"
            for photo in (local if local.is_file() else None, film.get("poster")):
                if not photo:
                    continue
                try:
                    self.api("sendPhoto", chat_id=chat_id, photo=photo, caption=text,
                             parse_mode="HTML", reply_markup=markup)
                    return
                except (TelegramError, OSError) as exc:
                    print(f"Постер не отправился ({exc})", flush=True)
        self.api("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                 reply_markup=markup, link_preview_options={"is_disabled": True})

    def send_next(self, chat_id: int, header: str = "🍿 Смотрим дальше") -> None:
        films, state = self.films(), self.state()
        film = m.next_film(films, state, self.today())
        if film:
            self.send_card(chat_id, film, header)
            return
        self.send(chat_id, reports.end_of_queue_text(films, state))

    def list_markup(self, page: int) -> dict:
        films, state = self.films(), self.state()
        order = m.ordered(films, state.order)
        nxt = m.next_film(films, state, self.today())
        pages = max(1, -(-len(order) // PAGE_SIZE))
        page = max(0, min(page, pages - 1))
        rows = []
        for i, film in enumerate(order[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], page * PAGE_SIZE + 1):
            icon = m.status_icon(film, state, nxt, self.today())
            rows.append([{"text": f"{icon} {i}. {film['title']}", "callback_data": f"t:{film['id']}:{page}"}])
        nav = []
        if page > 0:
            nav.append({"text": "◀️", "callback_data": f"l:{page - 1}"})
        nav.append({"text": f"{page + 1}/{pages}", "callback_data": f"l:{page}"})
        if page < pages - 1:
            nav.append({"text": "▶️", "callback_data": f"l:{page + 1}"})
        rows.append(nav)
        return {"inline_keyboard": rows}

    def send_list(self, chat_id: int, page: int | None = None) -> None:
        films, state = self.films(), self.state()
        if page is None:
            nxt = m.next_film(films, state, self.today())
            order = m.ordered(films, state.order)
            index = next((i for i, f in enumerate(order) if nxt and f["id"] == nxt["id"]), 0)
            page = index // PAGE_SIZE
        self.send(chat_id, m.list_text(films, state, self.today()), self.list_markup(page))

    def send_stats(self, chat_id: int) -> None:
        if self.allow_action(chat_id, "stats", COMMAND_INTERVAL):
            self.send(chat_id, m.stats_text(self.films(), self.state(), self.today()))

    # ---------- обработка ----------

    def voter_key(self, user_id: int) -> str:
        return hmac.new(self.token.encode(), str(user_id).encode(), "sha256").hexdigest()

    def send_report(self, chat_id: int, text: str) -> None:
        # Строки отчётов содержат только завершённые теги HTML.
        block = ""
        for line in text.splitlines():
            if len((block + line).encode("utf-16-le")) > 8000 and block:
                self.send(chat_id, block.rstrip())
                block = ""
            block += line + "\n"
        if block.strip():
            self.send(chat_id, block.rstrip())

    def request_poll(self, chat_id: int, arg: str, reply: dict) -> None:
        state = self.state()
        films = m.ordered(self.films(), state.order)
        reply_id = (reply.get("poll") or {}).get("id")
        if arg:
            if not arg.isascii() or not arg.isdecimal() or len(arg) > 6 or not 1 <= int(arg) <= len(films):
                self.send(chat_id, "Укажи номер фильма из /list, например <code>/poll 3</code>.")
                return
            film_id = films[int(arg) - 1]["id"]
        elif reply_id:
            film_id = state.polls.get(reply_id)
        else:
            film_id = state.last_watched()
        if not film_id or film_id not in state.watched or not m.find(films, film_id):
            self.send(chat_id, "Выбери просмотренный фильм из /list.")
            return
        if not self.allow_action(chat_id, "poll", COMMAND_INTERVAL):
            return
        self.remember_replied_poll(state, chat_id, film_id, reply)
        pending = state.deliveries.get(film_id)
        self.delivery.schedule(state, chat_id, film_id, card=bool(pending and pending.card))
        self.save(state, f"Запрошен опрос: {film_id}")
        self.delivery.deliver(film_id)

    def remember_replied_poll(self, state: m.State, chat_id: int, film_id: str, reply: dict) -> None:
        # Для старых опросов можно получить message_id из ответа на исходное сообщение.
        poll_id = (reply.get("poll") or {}).get("id")
        if (state.polls.get(poll_id) == film_id and reply.get("message_id")
                and (reply.get("chat") or {}).get("id") == chat_id):
            state.poll_messages.setdefault(poll_id, (self.delivery.destination(chat_id), reply["message_id"]))

    def handle_poll_answer(self, answer: dict) -> None:
        user = answer.get("user") or {}
        user_id = user.get("id")
        if user_id is None:
            return
        voter = self.voter_key(user_id)
        options = answer.get("option_ids") or []
        state = self.state()
        film_id = state.vote(answer.get("poll_id", ""), voter, options[0] + 1 if options else None)
        if film_id:
            self.save(state, f"Оценка: {film_id}")

    def handle_update(self, update: dict) -> None:
        update_id = update.get("update_id")
        if update_id is not None and update_id in self.state().recent_updates:
            return
        self._update_id = update_id
        try:
            if "poll_answer" in update:
                self.handle_poll_answer(update["poll_answer"])
            elif "callback_query" in update:
                self.handle_callback(update["callback_query"])
            elif "message" in update:
                self.handle_message(update["message"])
        finally:
            self._update_id = None

    def handle_message(self, message: dict) -> None:
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        user_id = (message.get("from") or {}).get("id")
        text = (message.get("text") or "").strip()
        if not text or chat_id is None or user_id is None:
            return
        parts = text.split(maxsplit=1)
        command, _, target = parts[0].lower().partition("@")
        if target and target != self.username:
            return
        command = MENU_COMMANDS.get(text, command)
        arg = parts[1] if len(parts) == 2 else ""
        if chat.get("type") == "private" and chat_id == user_id:
            if command == "/my" or (command == "/start" and (arg == "my" or chat_id not in self.chat_ids)):
                if self.allow_action(chat_id, "my", 3):
                    self.send_report(chat_id, reports.personal_text(self.films(), self.state(), self.voter_key(user_id)))
                return
        if chat_id not in self.chat_ids:
            return
        if command == "/my":
            if self.allow_action(chat_id, "my", COMMAND_INTERVAL):
                self.send(chat_id, "Личные оценки доступны в чате с ботом.", {"inline_keyboard": [[
                    {"text": "🎟 Мои оценки", "url": f"https://t.me/{self.username}?start=my"},
                ]]})
            return
        if user_id not in self.operator_ids:
            return
        if command == "/stats":
            self.send_stats(chat_id)
        elif command in REPORTS or command == "/forecast":
            if self.allow_action(chat_id, command, COMMAND_INTERVAL):
                films, state = self.films(), self.state()
                report = (m.forecast_text(films, state, self.today()) if command == "/forecast"
                          else REPORTS[command](films, state))
                self.send_report(chat_id, report)
        elif command == "/poll":
            self.request_poll(chat_id, arg, message.get("reply_to_message") or {})
        elif command == "/undo":
            if self.allow_action(chat_id, "undo", 2):
                self.undo(chat_id, message.get("reply_to_message") or {})
        elif command == "/order":
            if self.allow_action(chat_id, "order", PROGRESS_INTERVAL):
                self.toggle_order(chat_id)
        elif command == "/list":
            if self.allow_action(chat_id, "list", COMMAND_INTERVAL):
                self.send_list(chat_id)
        elif command in ("/start", "/help", "/next") and self.allow_action(chat_id, "messages", COMMAND_INTERVAL):
            if command == "/next":
                self.send_next(chat_id)
            else:
                self.send(chat_id, HELP)

    def undo(self, chat_id: int, reply: dict | None = None) -> None:
        state = self.state()
        last = state.last_watched()
        if not last:
            self.send(chat_id, "Пока нечего отменять.")
            return
        self.remember_replied_poll(state, chat_id, last, reply or {})
        refs = state.poll_refs(last)
        state.unmark(last)
        self.save(state, f"Снята отметка: {last}")
        self.last_action.pop((chat_id, "progress"), None)
        self.delivery.stop(refs)
        film = m.find(self.films(), last)
        title = film["title"] if film else last
        self.send(chat_id, f"↩️ Отметка с «{escape(title)}» снята.")

    def toggle_order(self, chat_id: int) -> None:
        state = self.state()
        state.order = "chrono" if state.order == "release" else "release"
        self.save(state, f"Порядок: {state.order}")
        self.send(chat_id, f"🔀 Теперь смотрим {m.ORDERS[state.order]}.")
        self.send_next(chat_id)

    def handle_callback(self, query: dict) -> None:
        data = query.get("data") or ""
        message = query.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id not in self.chat_ids:
            self.answer(query)
            return
        if (query.get("from") or {}).get("id") not in self.operator_ids:
            self.answer(query, "Управление марафоном доступно владельцу бота.")
            return
        kind, _, rest = data.partition(":")
        if kind in ("w", "s", "t"):
            self.change_film(query, kind, rest)
            return
        if kind == "list" or (kind == "l" and "photo" in message):
            if not self.allow_action(chat_id, "list", COMMAND_INTERVAL):
                self.answer(query, "Список уже отправлен. Подожди несколько секунд.")
                return
            self.answer(query)
            self.send_list(chat_id)
            return
        self.answer(query)
        if kind == "stats":
            self.send_stats(chat_id)
        elif kind == "l" and rest.isdecimal() and len(rest) <= 6:
            if self.allow_action(chat_id, "navigation", 2):
                self.refresh_list(message, int(rest))

    def change_film(self, query: dict, kind: str, rest: str) -> None:
        message = query["message"]
        chat_id = message["chat"]["id"]
        films, state = self.films(), self.state()
        if kind == "t":
            film_id, _, page = rest.rpartition(":")
            if not page.isdecimal() or len(page) > 6:
                self.answer(query, "Открой список заново через /list.")
                return
        else:
            film_id = rest
            current = m.next_film(films, state, self.today())
            if not current or current["id"] != film_id:
                self.answer(query, "Это устаревшая карточка. Текущий фильм доступен в /next.")
                return
        film = m.find(films, film_id)
        if not film:
            self.answer(query, "Фильм не найден")
            return
        removing = kind == "t" and (film_id in state.watched or film_id in state.skipped)
        if not removing and not m.is_released(film, self.today()):
            self.answer(query, "Фильм ещё не вышел.")
            return
        if not self.allow_action(chat_id, "progress", PROGRESS_INTERVAL):
            self.answer(query, f"Подожди до {PROGRESS_INTERVAL} секунд и попробуй ещё раз.")
            return

        refs = state.poll_refs(film_id)
        if removing:
            state.unmark(film_id)
            notice = "⬜ Снята отметка"
        elif kind == "s":
            state.skip(film_id)
            self.delivery.schedule(state, chat_id, film_id, poll=False)
            notice = "⏭ Пропустили"
        else:
            state.mark_watched(film_id, self.today())
            self.delivery.schedule(state, chat_id, film_id)
            notice = "✅ Посмотрели"
        self.save(state, f"{notice}: {film['title']}")
        if kind == "t":
            self.refresh_list(message, int(page))
        else:
            footer = notice if kind == "s" else f"{notice} {self.today():%d.%m.%Y}"
            self.close_card(message, footer)
        self.answer(query, f"{notice} — {film['title']}")
        if removing:
            self.delivery.stop(refs)
        else:
            self.delivery.deliver(film_id)

    def close_card(self, message: dict, footer: str) -> None:
        """Убирает кнопки с карточки и дописывает отметку."""
        chat_id = message["chat"]["id"]
        message_id = message["message_id"]
        try:
            if message.get("photo"):
                caption = (message.get("caption") or "")
                self.api("editMessageCaption", chat_id=chat_id, message_id=message_id,
                         caption=f"{caption}\n\n{footer}"[:1024],
                         caption_entities=message.get("caption_entities") or [],
                         reply_markup={"inline_keyboard": []})
            else:
                self.api("editMessageText", chat_id=chat_id, message_id=message_id,
                         text=f"{message.get('text') or ''}\n\n{footer}"[:4096],
                         entities=message.get("entities") or [],
                         link_preview_options={"is_disabled": True},
                         reply_markup={"inline_keyboard": []})
        except TelegramError as exc:
            print(f"Не удалось обновить карточку: {exc}", flush=True)

    def refresh_list(self, message: dict, page: int) -> None:
        try:
            self.api("editMessageText", chat_id=message["chat"]["id"], message_id=message["message_id"],
                     text=m.list_text(self.films(), self.state(), self.today()), parse_mode="HTML",
                     reply_markup=self.list_markup(page))
        except TelegramError as exc:
            if "not modified" not in str(exc):
                print(f"Не удалось обновить список: {exc}", flush=True)

    # ---------- цикл ----------

    def setup_commands(self) -> None:
        commands = [{"command": name, "description": desc} for name, desc in COMMANDS.items()]
        try:
            self.api("setMyCommands", commands=commands)
            registered = self.api("getMyCommands")
            if registered == commands:
                print(f"Telegram подтвердил меню из {len(commands)} команд.", flush=True)
            else:
                print("Меню Telegram отличается от настроенного списка команд.", flush=True)
        except TelegramError as exc:
            print(f"setMyCommands: {exc}", flush=True)

    def run(self, max_seconds: float | None = None, *, heartbeat: Path | None = None) -> None:
        self.username = self.api("getMe")["username"].lower()
        self.setup_commands()
        deadline = time.monotonic() + max_seconds if max_seconds else None
        offset: int | None = None
        print("Бот запущен, жду сообщений...", flush=True)
        while not self.stopping and (deadline is None or time.monotonic() < deadline):
            self.delivery.retry_pending()
            try:
                updates = get_updates(self.token, offset=offset, timeout=25)
            except TelegramError as exc:
                print(f"getUpdates: {exc}", flush=True)
                if self.stopping:
                    break
                if exc.code == 409:
                    print("Бот уже запущен где-то ещё (409 Conflict). Жду минуту.", flush=True)
                    time.sleep(60)
                else:
                    time.sleep(5)
                continue
            if heartbeat is not None:
                heartbeat.touch()
            for update in updates:
                try:
                    self.handle_update(update)
                except TelegramError as exc:
                    # Ошибки выдачи справки и команд чтения не меняют прогресс.
                    print(f"Telegram не принял сообщение: {exc}", flush=True)
                # При ошибке диска, Git или обработчика завершаем сессию до
                # подтверждения. Новая сессия получит необработанную часть пачки.
                offset = int(update["update_id"]) + 1
        if offset is not None:
            try:  # подтвердить последние апдейты, чтобы следующий запуск их не повторил
                get_updates(self.token, offset=offset, timeout=0)
            except TelegramError:
                pass
        print("Сессия завершена.", flush=True)
