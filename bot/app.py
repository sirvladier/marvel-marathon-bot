"""Интерактивный бот: long polling, кнопки, отметки просмотренного."""

from __future__ import annotations

import hmac
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import marathon as m
from .persist import commit_and_push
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

MENU = {
    "keyboard": [
        [{"text": "🎬 Что смотрим"}, {"text": "📋 Список"}],
        [{"text": "📊 Прогресс"}, {"text": "↩️ Отменить"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

HELP = (
    "🦸 <b>Марафон Marvel</b>\n\n"
    "Я подсказываю, какой фильм смотреть следующим, и запоминаю, что вы уже посмотрели.\n\n"
    "В группе команды доступны администраторам и операторам марафона.\n"
    "🎬 /next — следующий фильм: постер, оценки, синопсис\n"
    "📋 /list — весь список\n"
    "📊 /stats — прогресс и статистика\n"
    "Администраторы и операторы могут менять отметки через /list и /undo, пропускать фильмы "
    "и переключать порядок через /order.\n\n"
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
        self.last_action: dict[tuple[int, str], float] = {}
        self.admins: dict[int, tuple[float, set[int]]] = {}

    def allow_action(self, chat_id: int, category: str, interval: int) -> bool:
        key = (chat_id, category)
        now = time.monotonic()
        previous = self.last_action.get(key)
        if previous is not None and now - previous < interval:
            return False
        self.last_action[key] = now
        return True

    def can_manage(self, chat: dict, user: dict) -> bool:
        chat_id = chat["id"]
        if chat.get("type") == "private" or user.get("id") in self.operator_ids:
            return True
        now = time.monotonic()
        expires, user_ids = self.admins.get(chat_id, (0.0, set()))
        if now >= expires:
            try:
                members = self.api("getChatAdministrators", chat_id=chat_id)
                user_ids = {member["user"]["id"] for member in members}
                expires = now + 60
            except TelegramError:
                user_ids, expires = set(), now + 10
            self.admins[chat_id] = (expires, user_ids)
        return user.get("id") in user_ids

    # ---------- данные ----------

    def today(self) -> date:
        return datetime.now(self.tz).date()

    def films(self) -> list[dict]:
        return m.load_films(self.films_path)

    def state(self) -> m.State:
        return m.State.load(self.state_path)

    def save(self, state: m.State, message: str) -> None:
        state.save(self.state_path)
        if self.git_persist:
            commit_and_push(self.state_path, message)

    # ---------- отправка ----------

    def api(self, method: str, **params):
        return call(self.token, method, **params)

    def send(self, chat_id: int, text: str, markup: dict | None = None):
        if markup is None:
            markup = {"remove_keyboard": True} if chat_id < 0 else MENU
        return self.api(
            "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
            reply_markup=markup, link_preview_options={"is_disabled": True},
        )

    @staticmethod
    def card_markup(film: dict) -> dict:
        return {"inline_keyboard": [
            [{"text": "✅ Посмотрели", "callback_data": f"w:{film['id']}"}],
            [{"text": "⏭ Пропустить", "callback_data": f"s:{film['id']}"},
             {"text": "📋 Список", "callback_data": "list"}],
        ]}

    def send_card(self, chat_id: int, film: dict, header: str = "🍿 Смотрим дальше") -> None:
        films, state = self.films(), self.state()
        text = m.film_card(films, state, film, self.today(), header)
        markup = self.card_markup(film)
        if film.get("poster") and len(text) <= 1024:
            try:
                self.api("sendPhoto", chat_id=chat_id, photo=film["poster"], caption=text,
                         parse_mode="HTML", reply_markup=markup)
                return
            except TelegramError as exc:
                print(f"Постер не отправился ({exc}), шлю текстом", flush=True)
        self.api("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                 reply_markup=markup, link_preview_options={"is_disabled": True})

    def send_next(self, chat_id: int, header: str = "🍿 Смотрим дальше") -> None:
        films, state = self.films(), self.state()
        film = m.next_film(films, state, self.today())
        if film:
            self.send_card(chat_id, film, header)
            return
        upcoming = [f for f in m.ordered(films, state.order)
                    if f["id"] not in state.watched and not m.is_released(f, self.today())]
        if upcoming:
            film = upcoming[0]
            premiere = date.fromisoformat(film["release"]).strftime("%d.%m.%Y")
            self.send(chat_id, f"🎉 Всё, что вышло, просмотрено!\n\nСледующий — "
                               f"<b>{film['title']}</b>, премьера {premiere}.")
        else:
            self.send(chat_id, "🏆 <b>Марафон пройден!</b> Все фильмы просмотрены. Вы легенды.")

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

    # ---------- обработка ----------

    def send_rating_poll(self, chat_id: int, film: dict) -> None:
        state = self.state()
        if film["id"] in state.polls.values():
            return
        try:
            result = self.api(
                "sendPoll", chat_id=chat_id,
                question=f"Ваша оценка: «{film['title']}»?",
                options=[{"text": str(i)} for i in range(1, 11)],
                is_anonymous=False,
            )
        except TelegramError as exc:
            print(f"Опрос не отправился: {exc}", flush=True)
            return
        poll_id = ((result or {}).get("poll") or {}).get("id")
        if poll_id:
            state.polls[poll_id] = film["id"]
            self.save(state, f"Опрос: {film['title']}")

    def handle_poll_answer(self, answer: dict) -> None:
        user = answer.get("user") or {}
        user_id = user.get("id")
        if user_id is None:
            return
        voter = hmac.new(self.token.encode(), str(user_id).encode(), "sha256").hexdigest()
        options = answer.get("option_ids") or []
        state = self.state()
        film_id = state.vote(answer.get("poll_id", ""), voter, options[0] + 1 if options else None)
        if film_id:
            self.save(state, f"Оценка: {film_id}")

    def handle_update(self, update: dict) -> None:
        if "poll_answer" in update:
            self.handle_poll_answer(update["poll_answer"])
            return
        if "callback_query" in update:
            self.handle_callback(update["callback_query"])
            return
        message = update.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        text = (message.get("text") or "").strip()
        if chat_id not in self.chat_ids or not text:
            return
        command, _, target = text.split()[0].lower().partition("@")
        if target and target != self.username:
            return
        command = MENU_COMMANDS.get(text, command)
        if command not in ("/start", "/help", "/next", "/list", "/stats", "/undo", "/order"):
            return
        anonymous_admin = (message.get("sender_chat") or {}).get("id") == chat_id
        if not anonymous_admin and not self.can_manage(message["chat"], message.get("from") or {}):
            return
        if command in ("/undo", "/order"):
            if not self.allow_action(chat_id, "progress", PROGRESS_INTERVAL):
                return
        elif not self.allow_action(chat_id, "messages", COMMAND_INTERVAL):
            return
        if command in ("/start", "/help"):
            self.send(chat_id, HELP)
        elif command == "/next":
            self.send_next(chat_id)
        elif command == "/list":
            self.send_list(chat_id)
        elif command == "/stats":
            self.send(chat_id, m.stats_text(self.films(), self.state(), self.today()))
        elif command == "/undo":
            self.undo(chat_id)
        elif command == "/order":
            self.toggle_order(chat_id)

    def undo(self, chat_id: int) -> None:
        state = self.state()
        last = state.last_watched()
        film = m.find(self.films(), last) if last else None
        if not last:
            self.send(chat_id, "Пока нечего отменять.")
            return
        state.unmark(last)
        self.save(state, f"Снята отметка: {last}")
        title = film["title"] if film else last
        self.send(chat_id, f"↩️ Отметка с «{title}» снята.")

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
            self.api("answerCallbackQuery", callback_query_id=query["id"])
            return
        films = self.films()
        notice = None
        kind, _, rest = data.partition(":")
        if kind in ("w", "s", "t"):
            if kind in ("s", "t") and not self.can_manage(message["chat"], query.get("from") or {}):
                self.api("answerCallbackQuery", callback_query_id=query["id"],
                         text="Эта кнопка доступна администраторам и операторам марафона.")
                return
            if kind in ("w", "s"):
                current = m.next_film(films, self.state(), self.today())
                if not current or current["id"] != rest:
                    self.api("answerCallbackQuery", callback_query_id=query["id"],
                             text="Это устаревшая карточка. Текущий фильм доступен в /next.")
                    return
            if not self.allow_action(chat_id, "progress", PROGRESS_INTERVAL):
                self.api("answerCallbackQuery", callback_query_id=query["id"],
                         text=f"Подождите до {PROGRESS_INTERVAL} секунд и попробуйте ещё раз.")
                return

        if kind in ("w", "s"):
            film = m.find(films, rest)
            state = self.state()
            if not film:
                notice = "Фильм не найден"
            elif kind == "w":
                if state.mark_watched(film["id"], self.today()):
                    self.save(state, f"Посмотрели: {film['title']}")
                    notice = f"✅ {film['title']} — посмотрели!"
                    self.close_card(message, f"✅ Посмотрели {self.today().strftime('%d.%m.%Y')}")
                    self.api("answerCallbackQuery", callback_query_id=query["id"], text=notice)
                    self.send_rating_poll(chat_id, film)
                    self.send_next(chat_id)
                    return
                notice = "Уже отмечен"
            else:
                if state.skip(film["id"]):
                    self.save(state, f"Пропустили: {film['title']}")
                    self.close_card(message, "⏭ Пропустили")
                    self.api("answerCallbackQuery", callback_query_id=query["id"], text="⏭ Пропускаем")
                    self.send_next(chat_id)
                    return
                notice = "Уже отмечен"
        elif kind == "t":
            film_id, _, page = rest.rpartition(":")
            film = m.find(films, film_id)
            state = self.state()
            if film:
                if film_id in state.watched or film_id in state.skipped:
                    state.unmark(film_id)
                    notice = f"⬜ {film['title']} — не смотрели"
                else:
                    state.mark_watched(film_id, self.today())
                    notice = f"✅ {film['title']} — посмотрели"
                self.save(state, notice.split(" ", 1)[1])
                self.refresh_list(message, int(page or 0))
                if film_id in state.watched:
                    self.api("answerCallbackQuery", callback_query_id=query["id"], text=notice)
                    self.send_rating_poll(chat_id, film)
                    self.send_next(chat_id)
                    return
        elif kind == "list" or (kind == "l" and "photo" in message):
            if self.allow_action(chat_id, "messages", COMMAND_INTERVAL):
                self.send_list(chat_id)
        elif kind == "l":
            if self.allow_action(chat_id, "navigation", 2):
                self.refresh_list(message, int(rest or 0))

        self.api("answerCallbackQuery", callback_query_id=query["id"], text=notice)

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
        try:
            self.api("setMyCommands", commands=[
                {"command": "next", "description": "Что смотрим дальше"},
                {"command": "list", "description": "Весь список и отметки"},
                {"command": "stats", "description": "Прогресс марафона"},
                {"command": "undo", "description": "Снять последнюю отметку"},
                {"command": "order", "description": "Порядок: выход / хронология"},
            ])
        except TelegramError as exc:
            print(f"setMyCommands: {exc}", flush=True)

    def run(self, max_seconds: float | None = None) -> None:
        self.username = self.api("getMe")["username"].lower()
        self.setup_commands()
        deadline = time.monotonic() + max_seconds if max_seconds else None
        offset: int | None = None
        print("Бот запущен, жду сообщений...", flush=True)
        while deadline is None or time.monotonic() < deadline:
            try:
                updates = get_updates(self.token, offset=offset, timeout=25)
            except TelegramError as exc:
                print(f"getUpdates: {exc}", flush=True)
                if exc.code == 409:
                    print("Бот уже запущен где-то ещё (409 Conflict). Жду минуту.", flush=True)
                    time.sleep(60)
                else:
                    time.sleep(5)
                continue
            for update in updates:
                offset = int(update["update_id"]) + 1
                try:
                    self.handle_update(update)
                except Exception as exc:  # один кривой апдейт не должен ронять бота
                    print(f"Ошибка обработки {update.get('update_id')}: {exc!r}", flush=True)
        if offset is not None:
            try:  # подтвердить последние апдейты, чтобы следующий запуск их не повторил
                get_updates(self.token, offset=offset, timeout=0)
            except TelegramError:
                pass
        print("Сессия завершена.", flush=True)
