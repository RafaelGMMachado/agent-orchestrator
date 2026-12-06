"""Limites de chamadas simultâneas por backend e travas por repositório.

Só fazem diferença quando há tarefas em paralelo no mesmo processo (lote paralelo ou interface web).
Sem configuração (padrão), nada é limitado e o comportamento serial é o de sempre.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path

_guard = threading.Lock()
_semaphores: dict[tuple[str, int], threading.BoundedSemaphore] = {}
_repo_locks: dict[str, threading.RLock] = {}
# Contadores para diagnóstico e testes: backend -> (em uso agora, pico)
usage: dict[str, list[int]] = {}


def _limit_for(name: str, limits: dict | None) -> int:
    try:
        return int((limits or {}).get(name) or 0)
    except (TypeError, ValueError):
        return 0


@contextmanager
def backend_slot(name: str, limits: dict | None):
    """Ocupa uma vaga do backend durante a chamada. limite 0/ausente = sem limite."""
    limit = _limit_for(name, limits)
    sem = None
    if limit > 0:
        with _guard:
            sem = _semaphores.setdefault((name, limit), threading.BoundedSemaphore(limit))
        sem.acquire()
    with _guard:
        cur = usage.setdefault(name, [0, 0])
        cur[0] += 1
        cur[1] = max(cur[1], cur[0])
    try:
        yield
    finally:
        with _guard:
            usage[name][0] -= 1
        if sem is not None:
            sem.release()


def reset_usage() -> None:
    with _guard:
        usage.clear()


def repo_lock(repo) -> threading.RLock:
    """Trava por repositório para operações git que não podem ser simultâneas (worktree add, merge)."""
    key = str(Path(repo).resolve()).lower() if repo else ""
    with _guard:
        return _repo_locks.setdefault(key, threading.RLock())
