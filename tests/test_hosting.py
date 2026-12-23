import fcntl
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from bot import __main__ as cli
from bot.telegram import _connect_ipv6_first
from deploy import host
from tests.test_delivery import OfflineBot, vote


class HostingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name).resolve()
        shared = root / "shared"
        shared.mkdir()
        releases = root / "releases"
        releases.mkdir()
        paths = patch.multiple(host, ROOT=root, SHARED=shared, RELEASES=releases,
                               CURRENT=root / "current", STATE=shared / "state.json",
                               HEARTBEAT=shared / "last-poll", PAUSED=shared / "paused")
        paths.start()
        self.addCleanup(paths.stop)
        host.STATE.write_text('{"watched":{"iron-man":"2026-12-01"},"polls":{"q":"iron-man"}}')
        (shared / ".env").touch()

    def test_deploy_only_current_tested_commit(self):
        sha = "a" * 40
        main = sha + "\trefs/heads/main\n"
        with patch("deploy.host.subprocess.check_output") as refs:
            refs.return_value = main
            self.assertIsNone(host.published())
            refs.return_value += "b" * 40 + "\trefs/heads/production\n"
            self.assertIsNone(host.published())
            refs.return_value = main + sha + "\trefs/heads/production\n"
            self.assertEqual(host.published(), host.RELEASES / sha)

    def test_switch_preserves_progress_and_previous_version(self):
        old, previous, new = (host.RELEASES / (c * 40) for c in "abc")
        for version in (old, previous, new):
            version.mkdir()
        host.CURRENT.symlink_to(previous)
        host.backup()
        host.activate(new, previous)
        self.assertEqual(host.CURRENT.resolve(), new)
        self.assertTrue(previous.exists())
        self.assertFalse(old.exists())
        self.assertEqual(Path(host.environment()["BOT_STATE_PATH"]), host.STATE)
        saved, = (host.SHARED / "backups").glob("*.json")
        self.assertEqual(saved.read_bytes(), host.STATE.read_bytes())
        host.STATE.unlink()
        with patch.dict(os.environ, host.environment()):
            self.assertEqual(cli.main(["--dry-run"]), 2)

    def test_existing_lock_prevents_second_instance(self):
        with (host.SHARED / "run.lock").open("a") as lock, patch("deploy.host.supervise") as run:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            host.main()
            run.assert_not_called()

    def test_failed_candidate_restarts_old_version(self):
        old, new = (host.RELEASES / (c * 40) for c in "ab")
        old.mkdir()
        host.CURRENT.symlink_to(old)
        before, failed, restored = Mock(), Mock(), Mock()
        before.poll.return_value = restored.poll.return_value = None
        failed.poll.return_value = 1
        with patch("deploy.host.published", return_value=new), patch("deploy.host.prepare"), \
                patch("deploy.host.start", side_effect=[before, failed, restored]) as start, \
                patch("deploy.host.time.sleep", side_effect=lambda _: host.PAUSED.touch()):
            host.supervise(None)
        self.assertEqual(start.call_args_list, [call(old, None), call(new, None), call(old, None)])
        self.assertEqual(host.CURRENT.resolve(), old)
        before.terminate.assert_called_once()

    def test_finish_batch_on_stop(self):
        bot = OfflineBot(host.STATE)

        def poll(token, offset, timeout):
            bot.stopping = True
            return [{"update_id": 7, **vote("q")}] if offset is None else []

        with patch("bot.app.get_updates", side_effect=poll) as updates:
            bot.run(max_seconds=1, heartbeat=host.HEARTBEAT)
        self.assertTrue(host.HEARTBEAT.is_file())
        self.assertEqual(bot.state().our_score("iron-man"), 8)
        self.assertEqual(updates.call_count, 2)
        self.assertEqual(updates.call_args.kwargs, {"offset": 8, "timeout": 0})

    def test_ipv6_preferred_with_ipv4_fallback_and_long_read_timeout(self):
        v6 = ("2001:db8::1", 443)
        v4 = ("192.0.2.1", 443)
        addrs = [(socket.AF_INET, 1, 0, "", v4), (socket.AF_INET6, 1, 0, "", (*v6, 0, 0))]
        sock = Mock()
        with patch("socket.getaddrinfo", return_value=addrs), \
                patch("socket.create_connection", side_effect=[TimeoutError(), sock]) as connect:
            result = _connect_ipv6_first(("api.telegram.org", 443), 35)
        self.assertIs(result, sock)
        self.assertEqual(connect.call_args_list, [call(v6, 4, None), call(v4, 4, None)])
        sock.settimeout.assert_called_once_with(35)
