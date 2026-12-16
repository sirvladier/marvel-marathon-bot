"""Проверки Git без доступа к сети и к репозиторию пользователя."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bot.marathon import State
from bot.persist import PersistenceError, commit_and_push
from tests.test_delivery import OfflineBot, vote


class GitPersistenceTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        env = {
            "PATH": os.environ["PATH"], "HOME": str(self.base), "LANG": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "file",
            "GIT_AUTHOR_NAME": "Test", "GIT_COMMITTER_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        no_sleep = patch("bot.persist.time.sleep")
        no_sleep.start()
        self.addCleanup(no_sleep.stop)
        self.remote = self.base / "remote.git"
        self.local = self.base / "local"
        self.path = self.local / "data" / "state.json"
        self.git("init", "--bare", "-b", "main", self.remote)
        self.git("clone", self.remote, self.local)
        self.path.parent.mkdir()
        State(watched={"iron-man": "2026-12-14"}, polls={"p": "iron-man"}).save(self.path)
        self.git("add", "data/state.json", cwd=self.local)
        self.git("commit", "-m", "seed", cwd=self.local)
        self.git("push", "-u", "origin", "main", cwd=self.local)
        self.bot = OfflineBot(self.path)
        self.bot.git_persist = True

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.base, check=True, capture_output=True,
                              text=True, timeout=10).stdout.strip()

    def offline(self):
        self.git("remote", "set-url", "--push", "origin", self.base / "offline.git", cwd=self.local)

    def test_unpushed_commit_retried_with_clean_index(self):
        self.offline()
        with self.assertRaises(PersistenceError):
            self.bot.handle_update({"update_id": 512, **vote("p", score=10)})
        self.assertEqual(self.git("status", "--porcelain", cwd=self.local), "")
        self.git("remote", "set-url", "--push", "origin", self.remote, cwd=self.local)
        self.assertTrue(commit_and_push(self.path, "retry"))
        self.git("clone", self.remote, "fresh")
        saved = State.load(self.base / "fresh/data/state.json")
        self.assertEqual(saved.our_score("iron-man"), 10)
        self.assertEqual(saved.recent_updates, [512])

    def test_fresh_runner_replays_unconfirmed_vote_after_outage(self):
        self.offline()
        update = {"update_id": 213, **vote("p", score=9)}
        with self.assertRaises(PersistenceError):
            self.bot.handle_update(update)
        self.git("clone", self.remote, "fresh")
        fresh = OfflineBot(self.base / "fresh/data/state.json")
        fresh.git_persist = True
        self.assertFalse(fresh.state().votes)
        fresh.handle_update(update)
        fresh.handle_update(update)
        self.git("clone", self.remote, "after")
        saved = State.load(self.base / "after/data/state.json")
        self.assertEqual(saved.our_score("iron-man"), 9)
        self.assertEqual(saved.recent_updates, [213])

    def test_concurrent_catalog_update_rebases_without_losing_vote(self):
        other = self.base / "ratings"
        self.git("clone", self.remote, other)
        (other / "data/films.json").write_text("[]")
        self.git("add", "data/films.json", cwd=other)
        self.git("commit", "-m", "ratings", cwd=other)
        self.git("push", cwd=other)
        self.bot.handle_update({"update_id": 5, **vote("p", score=7)})
        self.git("clone", self.remote, "fresh")
        self.assertEqual(State.load(self.base / "fresh/data/state.json").our_score("iron-man"), 7)
        self.assertEqual((self.base / "fresh/data/films.json").read_text(), "[]")

    def test_commit_excludes_unrelated_staged_changes(self):
        (self.local / "unrelated.txt").write_text("do not publish")
        self.git("add", "unrelated.txt", cwd=self.local)
        self.bot.handle_update({"update_id": 10, **vote("p")})
        self.assertEqual(self.git("diff", "--cached", "--name-only", cwd=self.local), "unrelated.txt")
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", "main", cwd=self.remote), "data/state.json")
