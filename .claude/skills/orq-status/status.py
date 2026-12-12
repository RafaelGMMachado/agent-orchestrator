"""Resumo do estado do orquestrador: lê projects/*/tasks/*/state.json e imprime em texto.

Uso: python status.py [--todas] [--projeto NOME | --todos-projetos]
  --todas           mostra também as concluídas (por padrão só a contagem)
  --projeto         filtra por nome de projeto (padrão: todos)
  --todos-projetos  mostra todos os projetos, sem filtro
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[3]
PROJECTS = ROOT / "projects"
STALE_MINUTES = 30  # "running" sem atualização há tanto tempo é suspeito
DEFAULT_PROJECT = None  # sem filtro; use --projeto NOME

ICON = {
    "running": "🔵",
    "done": "🟢",
    "paused": "🟡",
    "failed": "🔴",
    "cancelled": "⚫",
    "new": "⚪",
}
LABEL = {
    "running": "em execução",
    "done": "concluída",
    "paused": "pausada",
    "failed": "falhou",
    "cancelled": "cancelada",
    "new": "na fila",
}
ORDER = ["running", "paused", "failed", "new", "done", "cancelled"]


def load_tasks(project_filter: str | None):
    tasks = []
    if not PROJECTS.is_dir():
        return tasks
    for state_file in PROJECTS.glob("*/tasks/*/state.json"):
        project = state_file.parent.parent.parent.name
        if project_filter and project != project_filter:
            continue
        try:
            s = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        s["_project"] = project
        s["_dir"] = state_file.parent
        tasks.append(s)
    return tasks


def first_line(text: str, limit: int = 70) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else "(sem título)"
    line = line.lstrip("# ").strip()
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def minutes_since(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return (datetime.now() - datetime.fromisoformat(iso)).total_seconds() / 60
    except ValueError:
        return None


def describe(t: dict) -> str:
    status = t.get("status", "new")
    icon = ICON.get(status, "❔")
    label = LABEL.get(status, status)
    line = f"{icon} {first_line(t.get('request', ''))}"
    details = []
    step = t.get("current_step")
    if step:
        visits = (t.get("visits") or {}).get(step, 0)
        step_txt = step if visits <= 1 else f"{step} x{visits}"
        details.append(f"etapa: {step_txt}")
    if t.get("workflow"):
        details.append(f"workflow: {t['workflow']}")
    if status == "paused" and t.get("pause_reason"):
        details.append(f"motivo: {t['pause_reason']}")
    if status == "failed" and t.get("last_failure"):
        details.append(f"falha: {first_line(t['last_failure'], 110)}")
    if status == "running":
        idle = minutes_since(t.get("updated_at"))
        if idle is not None and idle > STALE_MINUTES:
            details.append(f"⚠ sem atualização há {int(idle)} min (pode ter travado)")
    retries = [f"{k} x{v}" for k, v in (t.get("visits") or {}).items() if v > 1 and k != step]
    if retries:
        details.append("voltas: " + ", ".join(retries))
    head = f"   {label}"
    return line + "\n" + head + (" | " + " | ".join(details) if details else "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--todas", action="store_true")
    ap.add_argument("--projeto")
    ap.add_argument("--todos-projetos", action="store_true")
    args = ap.parse_args()

    if args.todos_projetos:
        project_filter = None
    else:
        project_filter = args.projeto or DEFAULT_PROJECT

    tasks = load_tasks(project_filter)
    if not tasks:
        print("Nenhuma tarefa encontrada em projects/*/tasks.")
        return 0

    by_project: dict[str, list[dict]] = {}
    for t in tasks:
        by_project.setdefault(t["_project"], []).append(t)

    print(f"Orquestrador · {datetime.now():%d/%m %H:%M}")
    print("Legenda: 🔵 em execução  🟡 pausada  🔴 falhou  ⚪ na fila  🟢 concluída  ⚫ cancelada\n")

    for project in sorted(by_project):
        items = by_project[project]
        counts = {s: sum(1 for t in items if t.get("status") == s) for s in ORDER}
        summary = "  ".join(f"{ICON[s]} {counts[s]}" for s in ORDER if counts[s])
        print(f"## {project}  ({summary})")

        for status in ORDER:
            group = [t for t in items if t.get("status", "new") == status]
            group.sort(key=lambda t: t.get("updated_at") or "", reverse=True)
            if status == "done" and not args.todas:
                if group:
                    print(f"   🟢 {len(group)} concluída(s) (use --todas para listar)")
                continue
            for t in group:
                print("  " + describe(t).replace("\n", "\n  "))
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
