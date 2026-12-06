"""Registro de backends e resolução com fallback."""

from __future__ import annotations

from .base import Backend, BackendError, NeedsHuman, RunRequest
from .claude import ClaudeBackend
from .codex import CodexBackend
from .manual import ManualBackend
from .mock import MockBackend
from .ollama import OllamaBackend

BACKENDS: dict[str, type[Backend]] = {
    "claude": ClaudeBackend,
    "codex": CodexBackend,
    "ollama": OllamaBackend,
    "manual": ManualBackend,
    "mock": MockBackend,
}

_ROLE_KEYS = {"backend", "fallback"}

__all__ = ["BACKENDS", "Backend", "BackendError", "NeedsHuman", "RunRequest", "make_backend", "resolve_backend"]


def make_backend(name: str, cfg: dict, console, role: str) -> Backend:
    if name not in BACKENDS:
        raise BackendError(f"backend desconhecido '{name}' (opções: {', '.join(BACKENDS)})")
    role_cfg = cfg["agents"].get(role, {})
    merged = {**(cfg["backends"].get(name) or {})}
    # opções definidas no papel (ex.: model) sobrescrevem as do backend
    if role_cfg.get("backend") == name:
        merged.update({k: v for k, v in role_cfg.items() if k not in _ROLE_KEYS})
    return BACKENDS[name](name, merged, console, role)


def resolve_backend(role: str, cfg: dict, console, dry_run: bool = False) -> Backend:
    if dry_run:
        return make_backend("mock", cfg, console, role)
    role_cfg = cfg["agents"][role]
    primary = make_backend(role_cfg["backend"], cfg, console, role)
    ok, msg = primary.available()
    if ok:
        return primary
    fallback = role_cfg.get("fallback")
    if fallback and fallback != primary.name:
        console.warn(f"{primary.name} indisponível para '{role}' ({msg}); usando fallback '{fallback}'")
        backup = make_backend(fallback, cfg, console, role)
        ok, msg2 = backup.available()
        if ok:
            return backup
        msg = f"{msg}; fallback: {msg2}"
    raise BackendError(f"nenhum backend disponível para '{role}': {msg}")
