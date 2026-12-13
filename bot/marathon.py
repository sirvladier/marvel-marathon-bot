"""Список фильмов, состояние марафона и тексты сообщений."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from html import escape
from pathlib import Path

ORDERS = {
    "release": "по дате выхода",
    "chrono": "по хронологии вселенной",
}


@dataclass
class State:
    watched: dict[str, str] = field(default_factory=dict)  # id -> дата просмотра
    skipped: list[str] = field(default_factory=list)
    order: str = "release"
    votes: dict[str, dict[str, int]] = field(default_factory=dict)  # id фильма -> {id голосующего: оценка}
    polls: dict[str, str] = field(default_factory=dict)  # poll_id -> id фильма

    @classmethod
    def load(cls, path: str | Path) -> "State":
        path = Path(path)
        if not path.is_file():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))
        order = raw.get("order", "release")
        return cls(
            watched=dict(raw.get("watched") or {}),
            skipped=list(raw.get("skipped") or []),
            order=order if order in ORDERS else "release",
            votes={k: dict(v) for k, v in (raw.get("votes") or {}).items()},
            polls=dict(raw.get("polls") or {}),
        )

    def save(self, path: str | Path) -> None:
        path = Path(path)
        data = {"order": self.order, "watched": self.watched, "skipped": self.skipped,
                "votes": self.votes, "polls": self.polls}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    def mark_watched(self, film_id: str, today: date) -> bool:
        if film_id in self.watched:
            return False
        self.watched[film_id] = today.isoformat()
        # Опрос от предыдущей отметки не должен блокировать отправку нового.
        self.polls = {poll_id: film for poll_id, film in self.polls.items() if film != film_id}
        if film_id in self.skipped:
            self.skipped.remove(film_id)
        return True

    def unmark(self, film_id: str) -> bool:
        changed = False
        if film_id in self.watched:
            del self.watched[film_id]
            changed = True
        if film_id in self.skipped:
            self.skipped.remove(film_id)
            changed = True
        return changed

    def skip(self, film_id: str) -> bool:
        if film_id in self.skipped or film_id in self.watched:
            return False
        self.skipped.append(film_id)
        return True

    def vote(self, poll_id: str, voter: str, score: int | None) -> str | None:
        """Записывает оценку из опроса. score=None — голос отозван. Возвращает id фильма."""
        film_id = self.polls.get(poll_id)
        if not film_id:
            return None
        film_votes = self.votes.setdefault(film_id, {})
        if score is None:
            film_votes.pop(voter, None)
        else:
            film_votes[voter] = score
        if not film_votes:
            del self.votes[film_id]
        return film_id

    def our_score(self, film_id: str) -> float | None:
        scores = list((self.votes.get(film_id) or {}).values())
        return sum(scores) / len(scores) if scores else None

    def last_watched(self) -> str | None:
        if not self.watched:
            return None
        # dict хранит порядок вставки: последний отмеченный — последний ключ
        return next(reversed(self.watched))


def load_films(path: str | Path) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["films"]


def ordered(films: list[dict], order: str) -> list[dict]:
    if order == "chrono":
        return sorted(films, key=lambda f: f["chrono"])
    return sorted(films, key=lambda f: f["release"])


def is_released(film: dict, today: date) -> bool:
    return date.fromisoformat(film["release"]) <= today


def next_film(films: list[dict], state: State, today: date) -> dict | None:
    for film in ordered(films, state.order):
        if film["id"] in state.watched or film["id"] in state.skipped:
            continue
        if is_released(film, today):
            return film
    return None


def find(films: list[dict], film_id: str) -> dict | None:
    return next((f for f in films if f["id"] == film_id), None)


# ---------- форматирование ----------

def progress_bar(done: int, total: int, width: int = 12) -> str:
    if total <= 0:
        return "░" * width
    filled = round(width * done / total)
    return "█" * filled + "░" * (width - filled)


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def runtime_text(minutes: int | None) -> str:
    if not minutes:
        return "—"
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours} ч {mins} мин"
    if hours:
        return f"{hours} ч"
    return f"{mins} мин"


def _num(value: float, digits: int = 1) -> str:
    return f"{value:.{digits}f}".replace(".", ",")


def ratings_line(film: dict) -> str:
    ratings = film.get("ratings") or {}
    parts = []
    if "imdb" in ratings:
        parts.append(f"IMDb <b>{_num(ratings['imdb'])}</b>")
    if "letterboxd" in ratings:
        parts.append(f"Letterboxd <b>{_num(ratings['letterboxd'])}</b>/5")
    if "kp" in ratings:
        parts.append(f"Кинопоиск <b>{_num(ratings['kp'])}</b>")
    if not parts:
        return "⭐ Оценок пока нет"
    return "⭐ " + " · ".join(parts)


def film_links(film: dict) -> str:
    links = []
    if film.get("imdb"):
        links.append(f'<a href="https://www.imdb.com/title/{film["imdb"]}/">IMDb</a>')
    if film.get("letterboxd"):
        links.append(f'<a href="https://letterboxd.com/film/{film["letterboxd"]}/">Letterboxd</a>')
    if film.get("kp"):
        links.append(f'<a href="https://www.kinopoisk.ru/film/{film["kp"]}/">Кинопоиск</a>')
    return " · ".join(links)


def watched_count(films: list[dict], state: State) -> int:
    ids = {f["id"] for f in films}
    return sum(1 for film_id in state.watched if film_id in ids)


def film_card(films: list[dict], state: State, film: dict, today: date, header: str = "🍿 Смотрим дальше") -> str:
    order = ordered(films, state.order)
    position = next(i for i, f in enumerate(order, 1) if f["id"] == film["id"])
    done = watched_count(films, state)
    total = len(films)
    lines = [
        f"{header}",
        "",
        f"🎬 <b>{escape(film['title'])}</b> ({film['year']})",
        f"<i>{escape(film['title_en'])}</i>",
        f"⏱ {runtime_text(film.get('runtime'))} · №{position} из {total} {ORDERS[state.order]}",
        "",
        ratings_line(film),
    ]
    if not is_released(film, today):
        lines.append(f"🔜 Премьера {date.fromisoformat(film['release']).strftime('%d.%m.%Y')}")
    if film.get("synopsis"):
        lines += ["", escape(film["synopsis"])]
    lines += [
        "",
        f"📊 {progress_bar(done, total)} {done}/{total}",
        film_links(film),
    ]
    return "\n".join(lines)


def status_icon(film: dict, state: State, nxt: dict | None, today: date) -> str:
    if film["id"] in state.watched:
        return "✅"
    if nxt and film["id"] == nxt["id"]:
        return "▶️"
    if film["id"] in state.skipped:
        return "⏭"
    if not is_released(film, today):
        return "🔜"
    return "⬜"


def list_text(films: list[dict], state: State, today: date) -> str:
    nxt = next_film(films, state, today)
    done = watched_count(films, state)
    lines = [
        f"📋 <b>Марафон Marvel</b> — {ORDERS[state.order]}",
        f"{progress_bar(done, len(films))} {done}/{len(films)}",
        "",
    ]
    for i, film in enumerate(ordered(films, state.order), 1):
        icon = status_icon(film, state, nxt, today)
        title = escape(film["title"])
        if nxt and film["id"] == nxt["id"]:
            title = f"<b>{title}</b>"
        score = state.our_score(film["id"])
        suffix = f" — {_num(score)}/10" if score is not None else ""
        lines.append(f"{icon} {i}. {title} ({film['year']}){suffix}")
    lines += ["", "✅ посмотрели · ▶️ следующий · ⏭ пропустили · 🔜 ещё не вышел",
              "Владелец бота может изменить отметку кнопкой под списком."]
    return "\n".join(lines)


def stats_text(films: list[dict], state: State, today: date) -> str:
    total = len(films)
    seen = [f for f in films if f["id"] in state.watched]
    left = [f for f in films if f["id"] not in state.watched and f["id"] not in state.skipped]
    minutes_seen = sum(f.get("runtime") or 0 for f in seen)
    minutes_left = sum(f.get("runtime") or 0 for f in left)
    percent = len(seen) / total * 100 if total else 0
    lines = [
        "📊 <b>Прогресс марафона</b>",
        "",
        f"{progress_bar(len(seen), total, 20)} {_num(percent)}%",
        "",
        f"✅ Посмотрели: {len(seen)} {plural(len(seen), 'фильм', 'фильма', 'фильмов')} · {runtime_text(minutes_seen)}",
        f"🎞 Осталось: {len(left)} {plural(len(left), 'фильм', 'фильма', 'фильмов')} · {runtime_text(minutes_left)}",
    ]
    if state.skipped:
        lines.append(f"⏭ Пропустили: {len(state.skipped)}")
    if minutes_left:
        evenings = -(-minutes_left // 240)
        lines.append(f"🛋 Это примерно {evenings} {plural(evenings, 'вечер', 'вечера', 'вечеров')} по 2 фильма")

    rated = [f for f in seen if (f.get("ratings") or {}).get("imdb")]
    if rated:
        best = max(rated, key=lambda f: f["ratings"]["imdb"])
        worst = min(rated, key=lambda f: f["ratings"]["imdb"])
        avg = sum(f["ratings"]["imdb"] for f in rated) / len(rated)
        lines += [
            "",
            f"⭐ Средний IMDb просмотренного: {_num(avg)}",
            f"🏆 Лучший по IMDb: {escape(best['title'])} ({_num(best['ratings']['imdb'])})",
        ]
        if worst["id"] != best["id"]:
            lines.append(f"🥲 Худший по IMDb: {escape(worst['title'])} ({_num(worst['ratings']['imdb'])})")
    ours = [(f, state.our_score(f["id"])) for f in seen if state.our_score(f["id"]) is not None]
    if ours:
        avg_ours = sum(score for _, score in ours) / len(ours)
        top = max(ours, key=lambda item: item[1])
        lines += ["", f"🗳 Наша средняя оценка: {_num(avg_ours)}/10",
                  f"❤️ Наш любимый: {escape(top[0]['title'])} ({_num(top[1])})"]
        if len(ours) > 1:
            low = min(ours, key=lambda item: item[1])
            lines.append(f"💤 Меньше всего зашёл: {escape(low[0]['title'])} ({_num(low[1])})")
    last = state.last_watched()
    film = find(films, last) if last else None
    if film:
        lines += ["", f"🕓 Последний: {escape(film['title'])}, {date.fromisoformat(state.watched[last]).strftime('%d.%m.%Y')}"]
    return "\n".join(lines)
