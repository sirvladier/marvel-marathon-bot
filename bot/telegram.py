from __future__ import annotations

import json
import socket
import time
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, Request, build_opener, urlopen
from uuid import uuid4

from .config import flag


def _connect_ipv6_first(address, timeout, source_address=None):
    """Меняем только порядок TCP-подключения. Имя для TLS остаётся прежним."""
    host, port = address
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    last_error = None
    for family, _, _, _, target in sorted(addresses, key=lambda x: x[0] != socket.AF_INET6):
        try:
            sock = socket.create_connection(target[:2], min(timeout, 4), source_address)
        except OSError as exc:
            last_error = exc
            continue
        sock.settimeout(timeout)
        return sock
    raise last_error or OSError("Нет адресов для подключения к Telegram")


class _TelegramHTTPS(HTTPSHandler):
    def https_open(self, req):
        def connection(*args, **kwargs):
            conn = HTTPSConnection(*args, **kwargs)
            conn._create_connection = _connect_ipv6_first
            return conn

        return self.do_open(connection, req)


class TelegramError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        retry_after: int | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def _api_call(
    token: str,
    method: str,
    payload: dict | None = None,
    timeout: int = 30,
    *,
    attachment: tuple[str, str, str, bytes] | None = None,
):
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urlencode(payload).encode("utf-8") if payload else None
    headers = {"User-Agent": "marvel-marathon-bot/1.0"}
    if attachment:
        field, filename, mime_type, content = attachment
        boundary = uuid4().hex
        fields = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            for name, value in (payload or {}).items()
        ]
        file_header = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n"
        )
        data = ("".join(fields) + file_header).encode() + content + f"\r\n--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    request = Request(
        url,
        data=data,
        headers=headers,
    )

    try:
        open_request = build_opener(_TelegramHTTPS()).open if flag("TELEGRAM_PREFER_IPV6") else urlopen
        with open_request(request, timeout=timeout) as response:
            raw = response.read()
    except HTTPError as exc:
        body = {}
        try:
            parsed = json.loads(exc.read().decode("utf-8", "replace"))
            if isinstance(parsed, dict):
                body = parsed
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
        description = body.get("description") or f"HTTP {exc.code}"
        parameters = body.get("parameters") or {}
        raise TelegramError(
            description,
            code=exc.code,
            retry_after=parameters.get("retry_after"),
        ) from exc
    except (HTTPException, URLError, TimeoutError, OSError) as exc:
        raise TelegramError(f"сеть недоступна: {exc}") from exc

    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TelegramError("Telegram вернул некорректный ответ") from exc

    if not isinstance(result, dict) or not result.get("ok"):
        description = result.get("description") if isinstance(result, dict) else None
        raise TelegramError(description or "Telegram ответил ошибкой")

    return result.get("result")


def _call_with_retry(
    token: str,
    method: str,
    payload: dict[str, str] | None = None,
    *,
    attempts: int = 3,
    timeout: int = 30,
    attachment: tuple[str, str, str, bytes] | None = None,
):
    last_error: TelegramError | None = None

    for attempt in range(1, attempts + 1):
        try:
            return _api_call(token, method, payload, timeout, attachment=attachment)
        except TelegramError as exc:
            last_error = exc
            retryable = (
                exc.retry_after is not None
                or exc.code is None
                or exc.code >= 500
            )
            if not retryable or attempt == attempts:
                raise
            if exc.retry_after is not None and exc.retry_after > 30:
                raise
            delay = exc.retry_after if exc.retry_after is not None else 2**attempt
            print(
                f"Telegram {exc.code or 'API'}. Повтор через {delay} с ({attempt}/{attempts})",
                flush=True,
            )
            time.sleep(delay)

    raise last_error or TelegramError("не удалось выполнить запрос")


def get_updates(
    token: str,
    offset: int | None = None,
    timeout: int = 20,
) -> list[dict]:
    payload = {
        "timeout": str(timeout),
        "allowed_updates": json.dumps(["message", "callback_query", "poll_answer"]),
    }
    if offset is not None:
        payload["offset"] = str(offset)
    return _call_with_retry(
        token,
        "getUpdates",
        payload,
        attempts=2,
        timeout=timeout + 10,
    )


def _chat_title(chat: dict) -> str:
    if chat.get("title"):
        return chat["title"]
    name = " ".join(
        part for part in (chat.get("first_name"), chat.get("last_name")) if part
    )
    if name:
        return name
    if chat.get("username"):
        return "@" + chat["username"]
    return "без названия"


def find_chat(token: str, seconds: int = 60) -> int:
    print("Напиши боту /start в нужном чате.", flush=True)
    print(f"Слушаю Telegram {seconds} секунд...", flush=True)

    deadline = time.monotonic() + seconds
    found: dict[int, dict] = {}
    offset: int | None = None
    last_found_at: float | None = None

    try:
        while time.monotonic() < deadline:
            try:
                updates = get_updates(
                    token,
                    offset=offset,
                    timeout=5 if found else 20,
                )
            except TelegramError as exc:
                print(f"Ошибка: {exc}", flush=True)
                return 1

            for update in updates:
                update_id = update.get("update_id")
                if update_id is not None:
                    offset = int(update_id) + 1
                message = (
                    update.get("message")
                    or update.get("edited_message")
                    or update.get("channel_post")
                )
                if not message:
                    continue
                chat = message.get("chat") or {}
                chat_id = chat.get("id")
                if chat_id is None:
                    continue
                chat_id = int(chat_id)
                if chat_id not in found:
                    found[chat_id] = chat
                    last_found_at = time.monotonic()
                    print(
                        f"  ✅ {chat_id} — {_chat_title(chat)} "
                        f"({chat.get('type', '?')})",
                        flush=True,
                    )

            if last_found_at is not None and time.monotonic() - last_found_at >= 5:
                break
    except KeyboardInterrupt:
        print("\nОстановлено.", flush=True)

    if not found:
        print(
            "Ничего не нашёл. Проверь, что бот добавлен в чат, "
            "и напиши /start ещё раз.",
            flush=True,
        )
        return 1

    ids = ",".join(str(chat_id) for chat_id in found)
    print("\nГотово. Вставь id в секрет CHAT_ID:", flush=True)
    print(f"  CHAT_ID={ids}", flush=True)
    print("Если чатов несколько — они уже перечислены через запятую.", flush=True)
    return 0


def _payload(params: dict) -> dict[str, str]:
    result = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, (dict, list)):
            result[key] = json.dumps(value, ensure_ascii=False)
        elif isinstance(value, bool):
            result[key] = "true" if value else "false"
        else:
            result[key] = str(value)
    return result


def call(token: str, method: str, **params):
    """Любой метод Bot API: dict/list уходят как JSON, None пропускается."""
    if method == "answerCallbackQuery":
        return _call_with_retry(token, method, _payload(params), attempts=1, timeout=4)
    if method == "sendPoll":
        # Повторами управляет сохраняемая очередь. Не отправляем ещё два
        # одинаковых опроса подряд при обрыве соединения после отправки.
        return _call_with_retry(token, method, _payload(params), attempts=1)
    if method == "sendPhoto" and isinstance(params.get("photo"), Path):
        photo = params.pop("photo")
        return _call_with_retry(token, method, _payload(params),
                                attachment=("photo", photo.name, "image/jpeg", photo.read_bytes()))
    return _call_with_retry(token, method, _payload(params))
