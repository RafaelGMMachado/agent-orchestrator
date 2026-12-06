"""Templates simples: {{caminho.da.variavel}} ou {{caminho | texto padrão}}.

Usamos chaves duplas para não conflitar com código colado nos prompts.
"""

from __future__ import annotations

import re
from typing import Any

_PATTERN = re.compile(r"\{\{\s*([\w\.\-]+)\s*(?:\|\s*([^}]*?))?\s*\}\}")


def lookup(ctx: Any, path: str) -> Any:
    cur = ctx
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            cur = getattr(cur, part, None)
        if cur is None:
            return None
    return cur


def render(template: str, ctx: dict) -> str:
    def repl(match: re.Match) -> str:
        value = lookup(ctx, match.group(1))
        if value is None or (isinstance(value, str) and not value.strip()):
            return match.group(2) if match.group(2) is not None else ""
        return str(value)

    return _PATTERN.sub(repl, template or "")


def truncate(text: str, limit: int, where: str = "tail") -> str:
    """Corta textos longos mantendo o início ou o fim."""
    if text is None:
        return ""
    if limit <= 0 or len(text) <= limit:
        return text
    note = f"\n[... {len(text) - limit} caracteres omitidos ...]\n"
    if where == "head":
        return text[:limit] + note
    return note + text[-limit:]
