"""Обновление рейтингов, постеров и хронометража.

Источники без ключей:
- Кинопоиск: https://rating.kinopoisk.ru/<id>.xml — рейтинг КП и IMDb;
- Letterboxd: страница фильма — средняя оценка, постер, длительность.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

USER_AGENT = "Mozilla/5.0 (compatible; marvel-marathon-bot/1.0)"


def _get(url: str, timeout: int = 20, attempts: int = 3) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, attempts + 1):
        try:
            with urlopen(request, timeout=timeout) as response:
                raw = response.read()
                charset = response.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, "replace")
        except (URLError, TimeoutError, OSError):
            if attempt == attempts:
                raise
            time.sleep(2 * attempt)
    raise RuntimeError("unreachable")


def parse_kinopoisk_xml(xml: str) -> dict:
    result: dict = {}
    kp = re.search(r'<kp_rating num_vote="(\d+)">([\d.]+)</kp_rating>', xml)
    if kp and int(kp.group(1)) > 0 and float(kp.group(2)) > 0:
        result["kp"] = round(float(kp.group(2)), 1)
    imdb = re.search(r'<imdb_rating num_vote="(\d+)">([\d.]+)</imdb_rating>', xml)
    if imdb and int(imdb.group(1)) > 0 and float(imdb.group(2)) > 0:
        result["imdb"] = round(float(imdb.group(2)), 1)
    return result


def parse_letterboxd(html: str) -> dict:
    result: dict = {}
    match = re.search(r"/\* <!\[CDATA\[ \*/(.*?)/\* \]\]> \*/", html, re.S)
    if match:
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        aggregate = data.get("aggregateRating")
        rating = aggregate.get("ratingValue") if isinstance(aggregate, dict) else None
        if rating:
            result["letterboxd"] = round(float(rating), 2)
        if data.get("image"):
            result["poster"] = data["image"]
    runtime = re.search(r"(\d+)&nbsp;mins", html)
    if runtime:
        result["runtime"] = int(runtime.group(1))
    return result


def fetch_film(film: dict) -> dict:
    found: dict = {}
    if film.get("kp"):
        try:
            found.update(parse_kinopoisk_xml(_get(f"https://rating.kinopoisk.ru/{film['kp']}.xml")))
        except (URLError, TimeoutError, OSError, TypeError, ValueError) as exc:
            print(f"  КП {film['id']}: {exc}", flush=True)
    if film.get("letterboxd"):
        try:
            found.update(parse_letterboxd(_get(f"https://letterboxd.com/film/{film['letterboxd']}/")))
        except (URLError, TimeoutError, OSError, TypeError, ValueError) as exc:
            print(f"  Letterboxd {film['id']}: {exc}", flush=True)
    return found


def update_file(path: str | Path, pause: float = 0.5) -> int:
    """Обновляет рейтинги в films.json. Старые значения не стираются при сбое."""
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    changed = 0
    received = 0
    for film in data["films"]:
        found = fetch_film(film)
        if not found:
            continue
        if any(key in found for key in ("imdb", "kp", "letterboxd")):
            received += 1
        ratings = dict(film.get("ratings") or {})
        for key in ("imdb", "kp", "letterboxd"):
            if key in found:
                ratings[key] = found[key]
        updates = {"ratings": ratings}
        for key in ("poster", "runtime"):
            if key in found:
                updates[key] = found[key]
        for key, value in updates.items():
            if film.get(key) != value:
                film[key] = value
                changed += 1
        print(f"  {film['title']}: {ratings}", flush=True)
        time.sleep(pause)
    if not received:
        raise RuntimeError("Ни один источник не вернул рейтинги. Файл оставлен без изменений.")
    data["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return changed
