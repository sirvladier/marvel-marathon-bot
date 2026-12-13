"""Сохранение состояния коммитом в репозиторий (для запуска в GitHub Actions)."""

from __future__ import annotations

import subprocess
from pathlib import Path


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60)


def commit_and_push(path: str | Path, message: str) -> bool:
    """Коммитит файл и пушит. При гонке с другим коммитом делает rebase и повторяет."""
    path = Path(path).resolve()
    repo = path.parent
    _git("add", str(path), cwd=repo)
    if _git("diff", "--cached", "--quiet", cwd=repo).returncode == 0:
        return True
    result = _git("commit", "-m", f"{message} [skip ci]", cwd=repo)
    if result.returncode != 0:
        print(f"git commit: {result.stderr.strip()}", flush=True)
        return False
    for _ in range(3):
        if _git("push", cwd=repo).returncode == 0:
            return True
        pull = _git("pull", "--rebase", cwd=repo)
        if pull.returncode != 0:
            print(f"git pull: {pull.stderr.strip()}", flush=True)
            _git("rebase", "--abort", cwd=repo)
            return False
    print("git push не удался — состояние сохранено локально, запушу со следующим изменением", flush=True)
    return False
