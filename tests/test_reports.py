from collections import Counter
from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bot import marathon as m, reports, ratings
from bot.config import FILMS_PATH
from tests.test_delivery import OfflineBot, press


class ReportsTest(unittest.TestCase):
    def setUp(self):
        self.films = m.load_films(FILMS_PATH)
        self.state = m.State(
            watched={"iron-man": "2026-12-14", "incredible-hulk": "2026-12-14", "iron-man-2": "2026-12-15"},
            votes={"iron-man": {"a": 10, "b": 2}, "iron-man-2": {"a": 8}, "thor": {"b": 10}},
        )
        self.today = date(2026, 12, 16)

    def test_top_and_history_ignore_unmarked_and_include_unrated(self):
        top = reports.top_text(self.films, self.state)
        self.assertIn("1. <b>8,0</b> · Железный человек 2 (1)", top)
        self.assertIn("2. <b>6,0</b> · Железный человек (2)", top)
        self.assertIn("Невероятный Халк", top)
        self.assertNotIn("Тор", top)
        history = reports.history_text(self.films, self.state)
        self.assertLess(history.index("15.12.2026"), history.index("14.12.2026"))
        self.assertEqual(history.count("14.12.2026"), 1)
        self.assertNotIn("Тор", history)
        self.assertNotIn("10,0/10", m.list_text(self.films, self.state, self.today))

    def test_compare_handles_missing_sources_and_escapes_titles(self):
        film = {"id": "iron-man", "title": "A < B & C", "ratings": {"kp": 6.7}}
        result = reports.compare_text([film], self.state)
        self.assertIn("A &lt; B &amp; C", result)
        self.assertIn("<b>6,0</b> · — · 6,7 (-0,7)", result)

    def test_phases_are_explicit_and_independent_of_sorting(self):
        self.assertEqual(Counter(f["phase"] for f in self.films), {1: 6, 2: 6, 3: 11, 4: 7, 5: 6, 6: 3})
        self.assertEqual(m.find(self.films, "captain-marvel")["phase"], 3)
        text = reports.phases_text(m.ordered(self.films, "chrono"), self.state)
        self.assertIn("Фаза 1</b> · 3/6 · 7,0/10", text)
        self.assertIn("Фаза 6</b> · 0/3 · нет оценок", text)

    def test_forecast_uses_calendar_days_and_excludes_skipped(self):
        self.assertIn("18 вечеров", m.stats_text(self.films, self.state, self.today))
        self.assertIn("21.01.2027", m.forecast_text(self.films, self.state, self.today))
        self.state.skip("thor")
        self.assertIn("18 вечеров", m.stats_text(self.films, self.state, self.today))
        self.assertIn("20.01.2027", m.forecast_text(self.films, self.state, self.today))
        self.state.skip("captain-america")
        self.assertIn("17 вечеров", m.stats_text(self.films, self.state, self.today))

    def test_forecast_needs_two_days_and_cannot_precede_premiere(self):
        self.assertIn("два разных дня", m.forecast_text(self.films, m.State(), self.today))
        future = dict(self.films[3], release="2028-10-10")
        self.assertIn("10.10.2028", m.forecast_text(self.films[:3] + [future], self.state, self.today))
        self.state.unmark("iron-man-2")
        self.assertIn("два разных дня", m.forecast_text(self.films, self.state, self.today))

    def test_final_summary_delivered_only_after_every_movie_watched(self):
        with TemporaryDirectory() as tmp:
            bot = OfflineBot(Path(tmp) / "state.json")
            last = self.films[-1]["id"]
            self.state.watched = {f["id"]: self.today.isoformat() for f in self.films[:-1]}
            self.state.skip(last)
            self.state.save(bot.state_path)
            bot.send_next(100)
            self.assertIn("Пропущено фильмов — 1", bot.calls[-1][1]["text"])
            self.assertNotIn("Марафон пройден", bot.calls[-1][1]["text"])
            self.state.unmark(last)
            self.state.save(bot.state_path)
            bot.handle_update(press(f"w:{last}"))
            self.assertEqual(bot.methods()[-2:], ["sendPoll", "sendMessage"])
            summary = bot.calls[-1][1]["text"]
            self.assertIn("Марафон пройден", summary)
            self.assertIn("39 из 39", summary)
            self.assertIn("Любимые фильмы", summary)
            self.assertIn("Железный человек · от 2 до 10", summary)
            self.assertIn(m.runtime_text(sum(f["runtime"] for f in self.films)), summary)
            self.assertIn("/summary", summary)

    def test_full_catalog_can_be_sent_and_report_blocks_keep_html_balanced(self):
        with TemporaryDirectory() as tmp:
            bot = OfflineBot(Path(tmp) / "state.json")
            state = m.State(watched={f["id"]: "2026-12-16" for f in self.films},
                            votes={f["id"]: {"a": 10} for f in self.films})
            for fn in (reports.top_text, reports.history_text, reports.compare_text, reports.summary_text):
                text = fn(self.films, state)
                bot.send_report(100, text)
            bot.send_report(100, reports.compare_text(self.films * 3, state))
            self.assertGreater(len(bot.calls), 5)
            for _, params in bot.calls:
                text = params["text"]
                self.assertLessEqual(len(text.encode("utf-16-le")), 4096 * 2)
                self.assertEqual(text.count("<b>"), text.count("</b>"))


class RatingUpdateTest(unittest.TestCase):
    def test_total_outage_does_not_change_timestamp_or_data(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "films.json"
            original = json.dumps({"updated_at": "2026-01-01", "films": [{"id": "a", "title": "А"}]})
            path.write_text(original)
            with patch("bot.ratings.fetch_film", return_value={}), self.assertRaises(RuntimeError):
                ratings.update_file(path, pause=0)
            self.assertEqual(path.read_text(), original)

    def test_partial_refresh_preserves_phase_and_other_ratings(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "films.json"
            film = {"id": "a", "title": "А", "phase": 4, "ratings": {"imdb": 8.2, "kp": 7.0}}
            path.write_text(json.dumps({"films": [film]}))
            with patch("bot.ratings.fetch_film", return_value={"kp": 7.3}):
                self.assertEqual(ratings.update_file(path, pause=0), 1)
            saved = m.load_films(path)[0]
            self.assertEqual(saved["phase"], 4)
            self.assertEqual(saved["ratings"], {"imdb": 8.2, "kp": 7.3})
