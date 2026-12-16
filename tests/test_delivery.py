from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bot import marathon as m
from bot.app import Bot, COMMANDS
from bot.config import FILMS_PATH
from bot.persist import PersistenceError
from bot.telegram import TelegramError


def command(text, user=1, chat=100, **extra):
    return {"message": {"chat": {"id": chat, "type": "supergroup"}, "from": {"id": user},
                        "text": text, **extra}}


def press(data, user=1):
    return {"callback_query": {"id": "q", "from": {"id": user}, "data": data,
                               "message": {"chat": {"id": 100}, "message_id": 5, "text": "card"}}}


def vote(poll, user=2, score=8):
    return {"poll_answer": {"poll_id": poll, "user": {"id": user},
                            "option_ids": [] if score is None else [score - 1]}}


class OfflineBot(Bot):
    def __init__(self, path):
        super().__init__("1:fake", {100}, FILMS_PATH, path, operator_ids={1})
        self.username = "test_bot"
        self.calls = []
        self.fail = set()

    def today(self):
        return date(2026, 12, 16)

    def api(self, method, **params):
        self.calls.append((method, params))
        if method in self.fail:
            raise TelegramError(f"simulated {method}", code=400)
        if method == "getMe":
            return {"username": self.username}
        if method == "getMyCommands":
            return [{"command": name, "description": desc} for name, desc in COMMANDS.items()]
        if method == "sendPoll":
            number = self.methods().count("sendPoll")
            return {"poll": {"id": f"poll-{number}"}, "message_id": 200 + number}
        return {}

    def methods(self):
        return [method for method, _ in self.calls]


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"
        self.bot = OfflineBot(self.path)

    def test_expired_callback_does_not_block_poll_and_next(self):
        self.bot.fail = {"answerCallbackQuery", "editMessageText"}
        self.bot.handle_update(press("w:iron-man"))
        self.assertIn("sendPhoto", self.bot.methods())
        self.assertEqual(self.bot.state().polls, {"poll-1": "iron-man"})
        self.assertFalse(self.bot.state().deliveries)

    def test_failed_poll_only_is_retried_after_restart(self):
        self.bot.fail = {"sendPoll"}
        with patch("bot.delivery.time.time", return_value=100):
            self.bot.handle_update({"update_id": 101, **press("t:iron-man:0")})
        self.assertIn("sendPhoto", self.bot.methods())
        item = self.bot.state().deliveries["iron-man"]
        self.assertTrue(item.poll)
        self.assertFalse(item.card)
        self.assertEqual(item.retry_at, 130)
        self.assertEqual(len(item.destination), 64)
        restarted = OfflineBot(self.path)
        with patch("bot.delivery.time.time", return_value=129):
            restarted.delivery.retry_pending()
            self.assertFalse(restarted.calls)
        with patch("bot.delivery.time.time", return_value=130):
            restarted.delivery.retry_pending()
            restarted.delivery.retry_pending()
        self.assertEqual(restarted.methods(), ["sendPoll"])
        self.assertFalse(restarted.state().deliveries)
        self.assertEqual(restarted.state().polls, {"poll-1": "iron-man"})

    def test_card_failure_does_not_resend_poll(self):
        self.bot.fail = {"sendPhoto", "sendMessage"}
        self.bot.handle_update(press("w:iron-man"))
        self.assertFalse(self.bot.state().deliveries["iron-man"].poll)
        self.bot.fail.clear()
        with patch("bot.delivery.time.time", return_value=10**10):
            self.bot.delivery.retry_pending()
        self.assertEqual(self.bot.methods().count("sendPoll"), 1)
        self.assertEqual(self.bot.methods()[-1], "sendPhoto")
        self.assertFalse(self.bot.state().deliveries)

    def test_crash_after_progress_write_then_redelivery(self):
        update = {"update_id": 66, **press("t:iron-man:0")}
        with patch.object(self.bot.delivery, "deliver", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.bot.handle_update(update)
        restarted = OfflineBot(self.path)
        restarted.delivery.retry_pending()
        restarted.handle_update(update)
        self.assertEqual(restarted.methods(), ["sendPoll", "sendPhoto"])
        self.assertIn("iron-man", restarted.state().watched)
        self.assertFalse(restarted.state().deliveries)

    def test_failed_delivery_stops_after_two_retries_and_can_be_reissued(self):
        self.bot.fail = {"sendPoll"}
        self.bot.handle_update(press("w:iron-man"))
        for now in (10**10, 10**10 + 200, 10**10 + 400):
            with patch("bot.delivery.time.time", return_value=now):
                self.bot.delivery.retry_pending()
        self.assertFalse(self.bot.state().deliveries)
        self.assertEqual(self.bot.methods().count("sendPoll"), 3)
        self.assertIn("/poll 1", self.bot.calls[-1][1]["text"])
        self.bot.fail.clear()
        self.bot.handle_update(command("/poll"))
        self.assertEqual(self.bot.state().polls, {"poll-4": "iron-man"})

    def test_failed_git_push_stops_batch_without_acknowledgement(self):
        self.bot.git_persist = True
        m.State(watched={"iron-man": "2026-12-15"}, polls={"a": "iron-man"}).save(self.path)
        batch = [{"update_id": 10, **vote("a")}, {"update_id": 11, **command("/undo")}]
        with patch("bot.app.commit_and_push", return_value=False), \
                patch("bot.app.get_updates", return_value=batch) as updates:
            with self.assertRaises(PersistenceError):
                self.bot.run(max_seconds=1)
        updates.assert_called_once_with("1:fake", offset=None, timeout=25)
        self.assertIn("iron-man", self.bot.state().watched)
        self.assertNotIn(11, self.bot.state().recent_updates)

    def test_repeated_undo_and_order_are_ignored_after_restart(self):
        m.State(watched={"iron-man": "2026-12-14", "thor": "2026-12-15"}).save(self.path)
        updates = [{"update_id": 103, **command("/undo")}, {"update_id": 104, **command("/order")}]
        for update in updates:
            self.bot.handle_update(update)
        restarted = OfflineBot(self.path)
        for update in updates:
            restarted.handle_update(update)
        self.assertFalse(restarted.calls)
        self.assertEqual(list(restarted.state().watched), ["iron-man"])
        self.assertEqual(restarted.state().order, "chrono")
        restarted.handle_update({"update_id": 17, **command("/order")})
        self.assertEqual(restarted.state().order, "release")

    def test_late_vote_cannot_overwrite_newer_score(self):
        self.bot.handle_update(press("w:iron-man"))
        old = {"update_id": 81, **vote("poll-1", score=3)}
        self.bot.handle_update(old)
        self.bot.handle_update({"update_id": 82, **vote("poll-1", score=7)})
        OfflineBot(self.path).handle_update(old)
        self.assertEqual(self.bot.state().our_score("iron-man"), 7)

    def test_undo_works_immediately_closes_poll_and_preserves_history_of_votes(self):
        self.bot.handle_update(press("w:iron-man"))
        self.bot.handle_update(vote("poll-1"))
        self.bot.handle_update(command("/undo"))
        self.assertIn(("stopPoll", {"chat_id": 100, "message_id": 201}), self.bot.calls)
        self.assertFalse(self.bot.state().watched)
        self.assertFalse(self.bot.state().polls)
        self.assertFalse(self.bot.state().poll_messages)
        self.bot.handle_update(vote("poll-1", score=2))
        self.assertEqual(self.bot.state().our_score("iron-man"), 8)
        self.bot.handle_update(press("w:iron-man"))
        self.assertEqual(self.bot.state().polls, {"poll-2": "iron-man"})
        self.assertEqual(self.bot.state().our_score("iron-man"), 8)

    def test_undo_cancels_pending_retry(self):
        self.bot.fail.add("sendPoll")
        self.bot.handle_update(press("w:iron-man"))
        self.bot.handle_update(command("/undo"))
        self.assertFalse(self.bot.state().deliveries)
        with patch("bot.delivery.time.time", return_value=10**10):
            self.bot.delivery.retry_pending()
        self.assertEqual(self.bot.methods().count("sendPoll"), 1)

    def test_list_removal_detaches_even_if_stop_poll_fails(self):
        self.bot.handle_update(press("t:iron-man:0"))
        restarted = OfflineBot(self.path)
        restarted.fail.add("stopPoll")
        restarted.handle_update(press("t:iron-man:0"))
        restarted.handle_update(vote("poll-1"))
        self.assertFalse(restarted.state().votes)
        self.assertFalse(restarted.state().polls)
        self.assertIn("stopPoll", restarted.methods())

    def test_poll_reissue_respects_list_order_and_keeps_old_votes(self):
        m.State(order="chrono", watched={"iron-man": "2026-12-14", "thor": "2026-12-15"},
                polls={"old": "iron-man", "other": "thor"}, votes={"iron-man": {"v": 9}}).save(self.path)
        self.bot.handle_update(command("/poll 3"))
        self.assertEqual(self.bot.state().polls, {"poll-1": "iron-man", "other": "thor"})
        self.bot.handle_update(vote("old"))
        self.assertEqual(self.bot.state().votes, {"iron-man": {"v": 9}})
        self.assertNotIn("sendPhoto", self.bot.methods())

    def test_reply_allows_closing_legacy_poll(self):
        m.State(watched={"iron-man": "2026-12-15"}, polls={"old": "iron-man"}).save(self.path)
        reply = {"message_id": 50, "chat": {"id": 100}, "poll": {"id": "old"}}
        self.bot.handle_update(command("/poll", reply_to_message=reply))
        self.assertIn(("stopPoll", {"chat_id": 100, "message_id": 50}), self.bot.calls)
        self.assertEqual(self.bot.state().polls, {"poll-1": "iron-man"})

    def test_old_poll_stays_valid_if_replacement_fails(self):
        self.bot.handle_update(press("w:iron-man"))
        self.bot.fail.add("sendPoll")
        self.bot.handle_update(command("/poll"))
        self.assertEqual(self.bot.state().polls, {"poll-1": "iron-man"})
        self.assertNotIn("stopPoll", self.bot.methods())
        self.bot.handle_update(vote("poll-1"))
        self.assertEqual(self.bot.state().our_score("iron-man"), 8)

    def test_list_immediately_after_next(self):
        self.bot.handle_update(command("/next"))
        self.bot.handle_update(press("list"))
        self.assertIn("Марафон Marvel", self.bot.calls[-1][1]["text"])

    def test_new_commands_authorized_and_registered(self):
        for name in ("top", "compare", "forecast", "history", "phases", "summary", "poll"):
            self.bot.handle_update(command("/" + name, user=2))
            self.bot.handle_update(command("/" + name, chat=999))
        self.assertFalse(self.bot.calls)
        self.bot.setup_commands()
        self.assertEqual(self.bot.methods(), ["setMyCommands", "getMyCommands"])
        self.assertEqual({cmd["command"] for cmd in self.bot.calls[0][1]["commands"]}, set(COMMANDS))
        for name in ("top", "compare", "forecast", "history", "phases", "summary"):
            self.bot.handle_update(command(f"/{name}@test_bot"))
        self.assertEqual(self.bot.methods().count("sendMessage"), 6)

    def test_personal_scores_only_in_own_private_chat(self):
        self.bot.handle_update(press("w:iron-man"))
        self.bot.handle_update(vote("poll-1", user=2, score=9))
        self.bot.handle_update(vote("poll-1", user=3, score=1))
        self.bot.handle_update(command("/my", user=2))
        group = self.bot.calls[-1][1]
        self.assertNotIn("9/10", group["text"])
        self.assertEqual(group["reply_markup"]["inline_keyboard"][0][0]["url"], "https://t.me/test_bot?start=my")
        for user, cmd, expected, other in [(2, "/start my", 9, 1), (3, "/my", 1, 9)]:
            self.bot.handle_update({"message": {"chat": {"id": user, "type": "private"},
                                                "from": {"id": user}, "text": cmd}})
            sent = self.bot.calls[-1][1]
            self.assertEqual(sent["chat_id"], user)
            self.assertIn(f">{expected}/10", sent["text"])
            self.assertNotIn(f">{other}/10", sent["text"])

    def test_invalid_poll_or_future_film_does_not_modify_state(self):
        for cmd in ("/poll", "/poll 0", "/poll 3", "/poll 999", "/poll -5", "/poll whatever"):
            self.bot.handle_update(command(cmd))
        with patch.object(self.bot, "today", return_value=date(2026, 12, 13)):
            self.bot.handle_update(press("t:avengers-doomsday:4"))
        self.assertNotIn("sendPoll", self.bot.methods())
        self.assertFalse(self.bot.state().watched)
