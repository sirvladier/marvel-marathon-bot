"""Доставка опросов и карточек после сохранения прогресса."""

from __future__ import annotations

import hmac
import time
from typing import TYPE_CHECKING

from . import marathon as m
from .telegram import TelegramError

if TYPE_CHECKING:
    from .app import Bot

RETRY_DELAYS = (30, 120)


class DeliveryQueue:
    def __init__(self, bot: Bot):
        self.bot = bot

    def destination(self, chat_id: int) -> str:
        # state.json лежит в публичном репозитории. Сам CHAT_ID в него не пишем.
        return hmac.new(self.bot.token.encode(), f"chat:{chat_id}".encode(), "sha256").hexdigest()

    def resolve(self, destination: str) -> int | None:
        return next((chat for chat in self.bot.chat_ids if self.destination(chat) == destination), None)

    def schedule(self, state: m.State, chat_id: int, film_id: str, *, poll=True, card=True) -> None:
        key = self.destination(chat_id)
        # Новая рекомендация заменяет ещё не отправленную старую для того же чата.
        if card:
            for other_id, other in list(state.deliveries.items()):
                if other.destination == key:
                    other.card = False
                    if not other.poll:
                        del state.deliveries[other_id]
        state.deliveries[film_id] = m.Delivery(key, poll=poll, card=card)

    def stop(self, refs: list[tuple[str, int]]) -> None:
        for destination, message_id in refs:
            chat_id = self.resolve(destination)
            if chat_id is None:
                continue
            try:
                self.bot.api("stopPoll", chat_id=chat_id, message_id=message_id)
            except TelegramError as exc:
                # Связь со старым ID уже удалена, поздние ответы не учитываются.
                print(f"Не удалось закрыть старый опрос: {exc}", flush=True)

    def _poll(self, chat_id: int, film: dict, state: m.State, item: m.Delivery) -> None:
        result = self.bot.api(
            "sendPoll", chat_id=chat_id,
            question=f"Ваша оценка: «{film['title']}»?",
            options=[{"text": str(i)} for i in range(1, 11)],
            is_anonymous=False,
        ) or {}
        poll_id = (result.get("poll") or {}).get("id")
        if not poll_id:
            raise TelegramError("Ответ без ID опроса")
        film_id = film["id"]
        previous = state.poll_refs(film_id)
        state.detach_polls(film_id)
        state.polls[poll_id] = film_id
        if result.get("message_id"):
            state.poll_messages[poll_id] = (item.destination, result["message_id"])
        item.poll = False
        if not item.card:
            del state.deliveries[film_id]
        # Сохраняем ID до следующего сетевого вызова. Повтор карточки не создаст новый опрос.
        self.bot.save(state, f"Опрос: {film['title']}")
        self.stop(previous)

    def deliver(self, film_id: str) -> None:
        state = self.bot.state()
        item = state.deliveries.get(film_id)
        if not item:
            return
        chat_id = self.resolve(item.destination)
        film = m.find(self.bot.films(), film_id)
        if chat_id is None or film is None:
            return
        retry_after = 0
        if item.poll and film_id in state.watched:
            try:
                self._poll(chat_id, film, state, item)
            except TelegramError as exc:
                retry_after = exc.retry_after or 0
                print(f"Не удалось отправить опрос: {exc}", flush=True)
        else:
            item.poll = False
        if item.card:
            try:
                self.bot.send_next(chat_id)
                item.card = False
            except TelegramError as exc:
                retry_after = max(retry_after, exc.retry_after or 0)
                print(f"Не удалось отправить рекомендацию: {exc}", flush=True)
        if film_id not in state.deliveries:
            return
        failed = item.poll or item.card
        exhausted = item.attempts >= len(RETRY_DELAYS)
        if failed and not exhausted:
            delay = max(retry_after, RETRY_DELAYS[item.attempts])
            item.retry_at = int(time.time()) + delay
            item.attempts += 1
        else:
            del state.deliveries[film_id]
        self.bot.save(state, f"Доставка: {film_id}")
        if failed and exhausted:
            commands = []
            if item.poll:
                order = m.ordered(self.bot.films(), state.order)
                position = next(i for i, f in enumerate(order, 1) if f["id"] == film_id)
                commands.append(f"опрос — <code>/poll {position}</code>")
            if item.card:
                commands.append("карточку — /next")
            try:
                self.bot.send(chat_id, "Не всё отправилось. Запросите ещё раз " + ", ".join(commands) + ".")
            except TelegramError:
                print(f"Не удалось отправить уведомление для {film_id}", flush=True)

    def retry_pending(self) -> None:
        for film_id, item in self.bot.state().deliveries.items():
            if item.retry_at <= time.time():
                self.deliver(film_id)
