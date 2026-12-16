"""Сводки марафона. Учитываем только текущие отметки и оценки к ним."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from html import escape
from statistics import mean

from . import marathon as m


def _seen(films: list[dict], state: m.State) -> list[dict]:
    return [f for f in films if f["id"] in state.watched]


def _ranked(films: list[dict], state: m.State) -> list[tuple[dict, float]]:
    pairs = [(f, score) for f in _seen(films, state)
             if (score := state.our_score(f["id"])) is not None]
    return sorted(pairs, key=lambda pair: -pair[1])


def top_text(films: list[dict], state: m.State) -> str:
    ranked = _ranked(films, state)
    lines = ["🏆 <b>Наш рейтинг</b>", "Средняя оценка из 10 · число голосов", ""]
    for index, (film, score) in enumerate(ranked, 1):
        votes = len(state.votes[film["id"]])
        lines.append(f"{index}. <b>{m.number(score)}</b> · {escape(film['title'])} ({votes})")
    unrated = [f for f in _seen(films, state) if not state.votes.get(f["id"])]
    if not ranked:
        lines.append("Пока нет оценок. Проголосуйте в опросе после просмотра.")
    if unrated:
        lines += ["", "<b>Ждут оценки</b>", *(escape(f["title"]) for f in unrated)]
    return "\n".join(lines)


def personal_text(films: list[dict], state: m.State, voter: str) -> str:
    seen = _seen(films, state)
    scores = [(f, score) for f in seen
              if (score := state.votes.get(f["id"], {}).get(voter)) is not None]
    if not scores:
        return "🎟 <b>Мои оценки</b>\nПока нет оценок. Проголосуй в опросе после просмотра."
    scores.sort(key=lambda pair: -pair[1])
    average = mean(score for _, score in scores)
    lines = ["🎟 <b>Мои оценки</b>", f"Оценено фильмов — {len(scores)} из {len(seen)}",
             f"Средняя оценка — {m.number(average)}/10", ""]
    for index, (film, score) in enumerate(scores, 1):
        lines.append(f"{index}. <b>{score}/10</b> · {escape(film['title'])}")
    return "\n".join(lines)


def compare_text(films: list[dict], state: m.State) -> str:
    lines = ["⚖️ <b>Как оцениваем мы и зрители</b>",
             "Наш балл · IMDb · Кинопоиск", "В скобках — наш балл минус оценка площадки.", ""]
    ranked = _ranked(films, state)
    if not ranked:
        return "⚖️ Для сравнения нужна хотя бы одна наша оценка."
    for film, score in ranked:
        ratings = film.get("ratings") or {}
        row = [f"<b>{m.number(score)}</b>"]
        for source in ("imdb", "kp"):
            rating = ratings.get(source)
            if rating is None:
                row.append("—")
            else:
                delta = round(score, 1) - rating
                diff = f"{delta:+.1f}".replace(".", ",") if abs(delta) >= 0.05 else "0,0"
                row.append(f"{m.number(rating)} ({diff})")
        lines.extend([escape(film["title"]), " · ".join(row)])
    return "\n".join(lines)


def history_text(films: list[dict], state: m.State) -> str:
    catalog = {film["id"]: film for film in films}
    history = [(key, day) for key, day in state.watched.items() if key in catalog]
    if not history:
        return "🗓 Просмотров пока нет."
    lines = ["🗓 <b>История просмотров</b>"]
    previous = None
    for key, day in sorted(history, key=lambda item: item[1], reverse=True):
        if previous != day:
            lines += ["", f"<b>{date.fromisoformat(day):%d.%m.%Y}</b>"]
            previous = day
        score = state.our_score(key)
        suffix = f" · {m.number(score)}/10" if score is not None else ""
        lines.append(f"• {escape(catalog[key]['title'])}{suffix}")
    return "\n".join(lines)


def phases_text(films: list[dict], state: m.State) -> str:
    phases = defaultdict(list)
    for film in films:
        phases[film.get("phase", 0)].append(film)
    lines = ["🎞 <b>Фазы MCU</b>", "Просмотрено · наша средняя оценка", ""]
    for phase, group in sorted(phases.items()):
        title = f"Фаза {phase}" if phase else "Вне фаз"
        seen = m.watched_count(group, state)
        scores = [score for _, score in _ranked(group, state)]
        average = f"{m.number(mean(scores))}/10" if scores else "нет оценок"
        lines += [f"<b>{title}</b> · {seen}/{len(group)} · {average}",
                  m.progress_bar(seen, len(group))]
    return "\n".join(lines)


def summary_text(films: list[dict], state: m.State) -> str:
    seen = _seen(films, state)
    total = len(films)
    title = "🏆 Марафон пройден!" if len(seen) == total else "🎬 Промежуточные итоги"
    minutes = sum(f.get("runtime") or 0 for f in seen)
    days = len({state.watched[f["id"]] for f in seen})
    votes = sum(len(state.votes.get(f["id"], {})) for f in seen)
    lines = [f"<b>{title}</b>", f"Посмотрели {len(seen)} из {total} · {m.runtime_text(minutes)}",
             f"Дней с просмотрами — {days} · оценок — {votes}"]
    skipped = sum(f["id"] in state.skipped for f in films)
    if skipped:
        lines.append(f"Пропустили {skipped}. Вернуть фильмы можно через /list.")
    ranked = _ranked(films, state)
    if ranked:
        lines += ["", "❤️ <b>Любимые фильмы</b>"]
        for film, score in ranked[:3]:
            lines.append(f"{escape(film['title'])} · {m.number(score)}/10")
        spreads = []
        for film, _ in ranked:
            scores = state.votes[film["id"]].values()
            if max(scores) > min(scores):
                spreads.append((max(scores) - min(scores), film, min(scores), max(scores)))
        if spreads:
            lines += ["", "💬 <b>Больше всего разошлись во мнениях</b>"]
            for _, film, low, high in sorted(spreads, key=lambda item: -item[0])[:3]:
                lines.append(f"{escape(film['title'])} · от {low} до {high}")
    if len(ranked) < len(seen):
        lines += ["", "После голосования откройте /summary, чтобы обновить итоги."]
    return "\n".join(lines)


def end_of_queue_text(films: list[dict], state: m.State) -> str:
    upcoming = m.ordered(m.remaining(films, state), "release")
    skipped = len(films) - len(upcoming) - m.watched_count(films, state)
    if not skipped and not upcoming:
        return summary_text(films, state)
    status = (f"⏭ Пропущено фильмов — {skipped}. Вернуть их можно через /list."
              if skipped else "🎉 Всё, что вышло, просмотрено!")
    if not upcoming:
        return f"Очередь закончилась. {status}"
    film = upcoming[0]
    premiere = date.fromisoformat(film["release"])
    return f"{status}\n\nСледующий — <b>{escape(film['title'])}</b>, премьера {premiere:%d.%m.%Y}."
