import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from bot import marathon as m
from bot.app import Bot
from bot.config import FILMS_PATH
from bot.ratings import parse_kinopoisk_xml, parse_letterboxd

TODAY = date(2026, 12, 13)


class FilmsDataTest(unittest.TestCase):
    def test_films_file_is_complete(self):
        films = m.load_films(FILMS_PATH)
        ids = [f["id"] for f in films]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(sorted(f["chrono"] for f in films), list(range(1, len(films) + 1)))
        for film in films:
            for key in ("title", "title_en", "year", "release", "synopsis"):
                self.assertTrue(film.get(key), f"{film['id']}: нет {key}")
            if m.is_released(film, TODAY):
                self.assertTrue(film.get("poster"), f"{film['id']}: нет постера")
                self.assertEqual(set(film["ratings"]), {"imdb", "kp", "letterboxd"}, film["id"])

    def test_cards_fit_photo_caption(self):
        films = m.load_films(FILMS_PATH)
        state = m.State()
        for film in films:
            self.assertLessEqual(len(m.film_card(films, state, film, TODAY)), 1024, film["id"])


class MarathonTest(unittest.TestCase):
    def setUp(self):
        self.films = m.load_films(FILMS_PATH)

    def test_next_skips_watched_and_respects_order(self):
        state = m.State(watched={"incredible-hulk": "2026-12-13"})
        self.assertEqual(m.next_film(self.films, state, TODAY)["id"], "iron-man")
        state.mark_watched("iron-man", TODAY)
        self.assertEqual(m.next_film(self.films, state, TODAY)["id"], "iron-man-2")
        state.order = "chrono"
        self.assertEqual(m.next_film(self.films, state, TODAY)["id"], "captain-america")

    def test_unreleased_film_is_not_next(self):
        state = m.State(watched={f["id"]: "2026-12-13" for f in self.films if f["id"] != "avengers-doomsday"})
        self.assertIsNone(m.next_film(self.films, state, TODAY))
        self.assertEqual(m.next_film(self.films, state, date(2027, 1, 1))["id"], "avengers-doomsday")

    def test_skip_undo_and_roundtrip(self):
        state = m.State()
        self.assertTrue(state.mark_watched("iron-man", TODAY))
        self.assertFalse(state.mark_watched("iron-man", TODAY))
        self.assertTrue(state.skip("thor"))
        self.assertEqual(m.next_film(self.films, state, TODAY)["id"], "incredible-hulk")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state.save(path)
            loaded = m.State.load(path)
        self.assertEqual(loaded.watched, {"iron-man": "2026-12-13"})
        self.assertEqual(loaded.skipped, ["thor"])
        self.assertEqual(loaded.last_watched(), "iron-man")
        loaded.unmark("iron-man")
        self.assertIsNone(loaded.last_watched())

    def test_texts(self):
        state = m.State(watched={"incredible-hulk": "2026-12-13"})
        text = m.list_text(self.films, state, TODAY)
        self.assertIn("✅ 2. Невероятный Халк", text)
        self.assertIn("▶️ 1. <b>Железный человек</b>", text)
        self.assertIn("🔜", text)
        stats = m.stats_text(self.films, state, TODAY)
        self.assertIn("Посмотрели: 1 фильм", stats)
        self.assertEqual(m.plural(22, "фильм", "фильма", "фильмов"), "фильма")
        self.assertEqual(m.runtime_text(126), "2 ч 6 мин")


class ParsersTest(unittest.TestCase):
    def test_kinopoisk(self):
        xml = ('<rating><kp_rating num_vote="764314">7.997</kp_rating>'
               '<imdb_rating num_vote="1262744">7.9</imdb_rating></rating>')
        self.assertEqual(parse_kinopoisk_xml(xml), {"kp": 8.0, "imdb": 7.9})
        self.assertEqual(parse_kinopoisk_xml('<kp_rating num_vote="0">0</kp_rating>'), {})

    def test_letterboxd(self):
        html = ('<script>/* <![CDATA[ */{"image":"https://x/p.jpg",'
                '"aggregateRating":{"ratingValue":3.83}}/* ]]> */</script> 126&nbsp;mins')
        self.assertEqual(parse_letterboxd(html), {"letterboxd": 3.83, "poster": "https://x/p.jpg", "runtime": 126})


class VotesTest(unittest.TestCase):
    def test_poll_votes_feed_stats(self):
        films = m.load_films(FILMS_PATH)
        state = m.State(watched={"iron-man": "2026-12-13", "incredible-hulk": "2026-12-12"},
                        polls={"p1": "iron-man", "p2": "incredible-hulk"})
        self.assertEqual(state.vote("p1", "Влад", 9), "iron-man")
        state.vote("p1", "Аня", 8)
        state.vote("p2", "Влад", 6)
        self.assertIsNone(state.vote("unknown", "Влад", 5))
        self.assertEqual(state.our_score("iron-man"), 8.5)
        stats = m.stats_text(films, state, TODAY)
        self.assertIn("Наш любимый: Железный человек (8,5)", stats)
        self.assertIn("— 8,5/10", m.list_text(films, state, TODAY))
        state.vote("p2", "Влад", None)
        self.assertIsNone(state.our_score("incredible-hulk"))


class FakeBot(Bot):
    def __init__(self, tmp: Path, operator_ids: set[int] | None = None):
        state = tmp / "state.json"
        m.State(watched={"incredible-hulk": "2026-12-13"}).save(state)
        super().__init__("1:x", {100}, FILMS_PATH, state, operator_ids={1} if operator_ids is None else operator_ids)
        self.calls = []
        self.username = "marvel_bot"

    def today(self):
        return TODAY

    def api(self, method, **params):
        self.calls.append((method, params))
        if method == "sendPoll":
            return {"poll": {"id": "poll-1"}}
        return {}


class BotFlowTest(unittest.TestCase):
    def test_custom_poster_and_fallback(self):
        from unittest.mock import Mock
        from bot.telegram import TelegramError

        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot(Path(tmp))
            film = bot.films()[0]
            bot.api = Mock(side_effect=[TelegramError("bad photo"), True])
            bot.send_card(100, film)
            custom, fallback = bot.api.call_args_list
            poster = custom.kwargs["photo"]
            self.assertTrue(poster.is_file())
            self.assertEqual(poster.name, film["id"] + ".jpg")
            self.assertEqual(fallback.kwargs["photo"], film["poster"])

    def test_watched_button_marks_and_sends_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot(Path(tmp))
            state = bot.state()
            state.polls = {"old-iron-man": "iron-man", "hulk-poll": "incredible-hulk"}
            state.votes = {"iron-man": {"previous-voter": 9}}
            state.save(bot.state_path)
            bot.handle_update({"callback_query": {
                "id": "q", "data": "w:iron-man", "from": {"id": 1},
                "message": {"chat": {"id": 100}, "message_id": 5, "photo": [{}], "caption": "card"},
            }})
            self.assertIn("iron-man", bot.state().watched)
            self.assertEqual(bot.state().polls, {"hulk-poll": "incredible-hulk", "poll-1": "iron-man"})
            methods = [c[0] for c in bot.calls]
            self.assertEqual(methods, ["editMessageCaption", "answerCallbackQuery", "sendPoll", "sendPhoto"])
            self.assertEqual(len(bot.calls[2][1]["options"]), 10)
            self.assertIn("Железный человек 2", bot.calls[-1][1]["caption"])
            bot.handle_update({"poll_answer": {"poll_id": "poll-1", "user": {"id": 1, "first_name": "Влад"},
                                               "option_ids": [9]}})
            bot.handle_update({"poll_answer": {"poll_id": "poll-1", "user": {"id": 2, "first_name": "Влад"},
                                               "option_ids": [7]}})
            self.assertEqual(len(bot.state().votes["iron-man"]), 3)
            self.assertEqual(bot.state().our_score("iron-man"), 9)

    def test_list_mark_sends_poll_and_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot(Path(tmp))
            bot.handle_update({"callback_query": {
                "id": "q", "data": "t:iron-man:0", "from": {"id": 1},
                "message": {"chat": {"id": 100}, "message_id": 6, "text": "list"},
            }})
            self.assertIn("iron-man", bot.state().watched)
            self.assertEqual([method for method, _ in bot.calls],
                             ["editMessageText", "answerCallbackQuery", "sendPoll", "sendPhoto"])
            self.assertEqual([o["text"] for o in bot.calls[-2][1]["options"]],
                             [str(i) for i in range(1, 11)])

    def test_list_toggle_and_foreign_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot(Path(tmp))
            bot.handle_update({"callback_query": {
                "id": "q", "data": "t:incredible-hulk:0", "from": {"id": 1},
                "message": {"chat": {"id": 100}, "message_id": 6, "text": "list"},
            }})
            self.assertNotIn("incredible-hulk", bot.state().watched)
            bot.calls.clear()
            bot.handle_update({"message": {"chat": {"id": 999}, "text": "/next"}})
            self.assertEqual(bot.calls, [])
            bot.handle_update({"message": {
                "chat": {"id": 100}, "from": {"id": 1}, "text": "📊 Прогресс",
            }})
            self.assertEqual(bot.calls[0][0], "sendMessage")

    def test_command_flood_is_limited_for_the_whole_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot(Path(tmp))
            for user_id in range(10):
                for command in ("/start@other_bot", "/start@marvel_bot", "📊 Прогресс", "/next"):
                    bot.handle_update({"message": {
                        "chat": {"id": 100}, "from": {"id": user_id}, "text": command,
                    }})
            self.assertEqual([method for method, _ in bot.calls], ["sendMessage", "sendMessage"])
            self.assertIn("Марафон Marvel", bot.calls[0][1]["text"])
            self.assertIn("Прогресс марафона", bot.calls[1][1]["text"])

    def test_stats_works_after_next_and_removes_only_the_reply_keyboard(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot(Path(tmp))
            message = {"chat": {"id": 100}, "from": {"id": 1}}
            bot.handle_update({"message": {**message, "text": "/next@marvel_bot"}})
            bot.handle_update({"message": {**message, "text": "/stats@marvel_bot"}})
            bot.handle_update({"callback_query": {
                "id": "q", "data": "stats", "from": message["from"], "message": message,
            }})
            self.assertEqual([method for method, _ in bot.calls],
                             ["sendPhoto", "sendMessage", "answerCallbackQuery"])
            self.assertIn({"text": "📊 Прогресс", "callback_data": "stats"},
                          bot.calls[0][1]["reply_markup"]["inline_keyboard"][1])
            self.assertEqual(bot.calls[1][1]["reply_markup"], {"remove_keyboard": True})

    def test_group_member_commands_get_no_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot(Path(tmp))
            for command in ("/start@marvel_bot", "📊 Прогресс", "/next", "/list", "/undo", "/order"):
                bot.handle_update({"message": {
                    "chat": {"id": 100, "type": "supergroup"}, "from": {"id": 2}, "text": command,
                }})
            self.assertEqual(bot.calls, [])

    def test_only_configured_operator_can_manage_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot(Path(tmp), operator_ids={2})
            chat = {"id": 100, "type": "supergroup"}
            bot.handle_update({"message": {"chat": chat, "sender_chat": chat, "text": "/stats"}})
            self.assertEqual(bot.calls, [])
            bot.handle_update({"message": {"chat": chat, "from": {"id": 2}, "text": "/stats"}})
            self.assertIn("Прогресс марафона", bot.calls[0][1]["text"])
            bot.handle_update({"callback_query": {
                "id": "q", "data": "t:thor:0", "from": {"id": 2},
                "message": {"chat": chat, "message_id": 6, "text": "list"},
            }})
            self.assertIn("thor", bot.state().watched)

    def test_member_cannot_change_arbitrary_or_stale_film(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = FakeBot(Path(tmp))
            message = {"chat": {"id": 100}, "message_id": 6, "text": "old"}
            for data in ("t:thor:0", "w:iron-man", "s:iron-man", "list"):
                bot.handle_update({"callback_query": {
                    "id": "q", "data": data, "from": {"id": 2}, "message": message,
                }})
            self.assertEqual(list(bot.state().watched), ["incredible-hulk"])
            self.assertEqual(bot.state().skipped, [])
            self.assertEqual([method for method, _ in bot.calls],
                             ["answerCallbackQuery"] * 4)


if __name__ == "__main__":
    unittest.main()
