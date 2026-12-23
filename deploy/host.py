"""Запускать из каталога бота на хостинге. Скрипт устанавливается отдельно от релизов."""

import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

REPO = "https://github.com/sirvladier/marvel-marathon-bot.git"
ROOT = Path(__file__).resolve().parent
SHARED = ROOT / "shared"
RELEASES = ROOT / "releases"
CURRENT = ROOT / "current"
PAUSED = SHARED / "paused"
HEARTBEAT = SHARED / "last-poll"
STATE = SHARED / "state.json"
BOT = [sys.executable, "-Bu", "-m", "bot"]
stopping = False


def log(message):
    print(datetime.now().isoformat(timespec="seconds"), message, flush=True)


def environment():
    return dict(os.environ, BOT_ENV_FILE=str(SHARED / ".env"), BOT_STATE_PATH=str(STATE),
                BOT_HEARTBEAT=str(HEARTBEAT), GIT_PERSIST="false", TELEGRAM_PREFER_IPV6="1")


def published():
    # Не ставить прошедшую тесты старую сборку поверх более свежего main.
    refs = subprocess.check_output(
        ["git", "ls-remote", REPO, "refs/heads/production", "refs/heads/main"],
        timeout=20, text=True,
    )
    heads = {ref: sha for sha, ref in (line.split() for line in refs.splitlines())}
    sha = heads.get("refs/heads/production")
    if sha and sha == heads.get("refs/heads/main") and re.fullmatch("[0-9a-f]{40}", sha):
        return RELEASES / sha
    return None


def prepare(release):
    if not release.is_dir():
        with tempfile.TemporaryDirectory(dir=RELEASES) as tmp:
            code = Path(tmp) / "code"
            subprocess.run(["git", "clone", "-q", "--depth=1", "--single-branch", "--no-tags",
                            "-b", "production", REPO, str(code)], check=True, timeout=120)
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=code, text=True).strip()
            if sha != release.name:
                raise RuntimeError("Во время загрузки изменилась версия")
            shutil.rmtree(code / ".git")
            code.rename(release)
    subprocess.run([*BOT, "--dry-run"], env=environment(), cwd=release, check=True,
                   stdout=subprocess.DEVNULL, timeout=20)
    log(f"Проверена версия {release.name}")


def backup():
    directory = SHARED / "backups"
    directory.mkdir(exist_ok=True)
    target = directory / f"{date.today().isoformat()}.json"
    if not target.exists():
        tmp = target.with_suffix(".tmp")
        shutil.copyfile(STATE, tmp)
        tmp.replace(target)
        for old in sorted(directory.glob("????-??-??.json"))[:-14]:
            old.unlink()
    for name in ("host.log", "bot.log"):
        path = SHARED / name
        if path.is_file() and path.stat().st_size > 2 * 1024 * 1024:
            shutil.copyfile(path, path.with_suffix(".log.1"))
            # Оба журнала открыты с O_APPEND, дескрипторы остаются действительными.
            path.write_bytes(b"")


def activate(release, previous):
    link = ROOT / "next"
    link.unlink(missing_ok=True)
    link.symlink_to(release)
    link.replace(CURRENT)
    log(f"Telegram подтвердил getUpdates, активна версия {release.name}")
    for path in RELEASES.iterdir():
        if path not in (release, previous) and re.fullmatch("[0-9a-f]{40}", path.name):
            shutil.rmtree(path)


def stop(child):
    if child.poll() is None:
        child.terminate()  # обработать текущую пачку и подтвердить offset
        try:
            child.wait(timeout=150)
        except subprocess.TimeoutExpired:
            log("Процесс не ответил на SIGTERM")
            child.kill()
            child.wait()


def start(release, lock):
    HEARTBEAT.unlink(missing_ok=True)
    with (SHARED / "bot.log").open("ab") as output:
        child = subprocess.Popen(BOT, cwd=release, env=environment(), stdin=subprocess.DEVNULL,
                                 stdout=output, stderr=subprocess.STDOUT, pass_fds=(lock.fileno(),))
    (SHARED / "bot.pid").write_text(str(child.pid))
    log(f"Запущен PID {child.pid}, версия {release.name}")
    return child


def supervise(lock):
    active = CURRENT.resolve(strict=True) if CURRENT.is_symlink() else None
    child = None
    next_check = 0
    retry_at = 0
    started = 0
    try:
        if active and not PAUSED.exists():
            child = start(active, lock)
            started = time.time()
        while not stopping and not PAUSED.exists():
            now = time.time()
            if child is not None and child.poll() is not None:
                log(f"Процесс завершился с кодом {child.returncode}")
                child = None
                retry_at = now + 10
            if child is not None:
                last = HEARTBEAT.stat().st_mtime if HEARTBEAT.exists() else started
                if now - last > 240:
                    log("Нет успешных getUpdates более четырёх минут")
                    stop(child)
                    child = None
            if now >= next_check:
                next_check = now + 90
                try:
                    backup()
                    candidate = published()
                    if candidate and candidate != active:
                        prepare(candidate)
                        if published() != candidate or stopping or PAUSED.exists():
                            continue
                        if child is not None:
                            stop(child)
                            child = None
                        if stopping or PAUSED.exists():
                            break
                        child = start(candidate, lock)
                        started = time.time()
                        while (child.poll() is None and not HEARTBEAT.exists() and
                               time.time() - started < 150 and not stopping and not PAUSED.exists()):
                            time.sleep(1)
                        if child.poll() is None and HEARTBEAT.exists():
                            activate(candidate, active)
                            active = candidate
                        else:
                            stop(child)
                            child = None
                            next_check = time.time() + 600
                            log("Новая версия не прошла проверку связи, возвращаем прежнюю")
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    log(f"Не удалось обновиться: {exc}")
            if child is None and active and time.time() >= retry_at and not stopping and not PAUSED.exists():
                child = start(active, lock)
                started = time.time()
            time.sleep(2)
    finally:
        if child is not None:
            stop(child)
        (SHARED / "bot.pid").unlink(missing_ok=True)


def shutdown(signum, frame):
    global stopping
    stopping = True


def main():
    os.umask(0o077)
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    with (SHARED / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if not STATE.is_file() or not (SHARED / ".env").is_file():
            sys.exit("Нет shared/state.json или shared/.env")
        if sys.argv[1:] == ["--stage"]:
            release = published()
            if release is None:
                sys.exit("Нет проверенного релиза для main")
            prepare(release)
            return
        if sys.argv[1:]:
            sys.exit("Допустимый параметр: --stage")
        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        supervise(lock)


if __name__ == "__main__":
    main()
