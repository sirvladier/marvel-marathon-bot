"""Сохранение состояния коммитом в репозиторий (для запуска в GitHub Actions)."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path


class PersistenceError(RuntimeError):
    """Нельзя подтверждать обновления Telegram, пока данные не сохранены."""


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60)


def commit_and_push(path: str | Path, message: str) -> bool:
    """Повторно отправляет и уже созданный коммит, даже если индекс чист."""
    path = Path(path).resolve()
    repo = path.parent
    for attempt in range(4):
        if attempt:
            time.sleep(2**attempt)
        try:
            if _git("add", "--", str(path), cwd=repo).returncode:
                continue
            diff = _git("diff", "--cached", "--quiet", "--", str(path), cwd=repo)
            if diff.returncode == 1:
                result = _git("commit", "-m", f"{message} [skip ci]", "--", str(path), cwd=repo)
                if result.returncode:
                    continue
            elif diff.returncode:
                continue
            if _git("push", cwd=repo).returncode == 0:
                return True
            if attempt < 3 and _git("pull", "--rebase", cwd=repo).returncode:
                # После конфликта сохраняем локальный коммит, не затираем чужие изменения.
                _git("rebase", "--abort", cwd=repo)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"Git недоступен ({type(exc).__name__}), попытка {attempt + 1}/4", flush=True)
    return False
