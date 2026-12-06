"""Limpeza do histórico de tarefas (main.py limpar).

Por padrão só LISTA o que sairia; apaga com confirmar=True. Nunca mexe em tarefa nova, pausada, em
execução ou travada por outro processo. Para cada tarefa concluída/cancelada/falha:
  - remove a cópia de trabalho (worktree) se ela estiver limpa (com alteração pendente: a tarefa fica);
  - apaga a branch se ela estiver integrada na branch base (git branch -d); branch não integrada fica;
  - apaga a pasta da tarefa e tira a tarefa dos lotes (lote vazio é apagado).
Também apaga arquivos soltos na pasta de tarefas (ex.: _log-*.txt) e worktrees órfãs (registradas na
pasta de worktrees do projeto, sem tarefa ativa, limpas e com a branch integrada).
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from . import gitutils
from .config import Project
from .state import Task

CLEANABLE = ("done", "cancelled", "failed")


@dataclass
class Plan:
    tasks: list[Task] = field(default_factory=list)
    worktrees: list[Path] = field(default_factory=list)  # worktrees a remover (de tarefas ou órfãs)
    branches: list[str] = field(default_factory=list)
    loose_files: list[Path] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)  # motivo de cada item mantido


def _worktree_clean(path: Path) -> bool:
    try:
        return not gitutils.status(path)
    except gitutils.GitError:
        return False


def plan_cleanup(project: Project, before: date | None = None, branches: bool = True) -> Plan:
    plan = Plan()
    tdir = project.tasks_dir
    if not tdir.is_dir():
        return plan
    git = project.has_repo and gitutils.is_repo(project.repo)
    base = project.base_branch
    active_worktrees: set[str] = set()
    active_branches: set[str] = set()
    for d in sorted(tdir.iterdir()):
        if d.is_file():
            plan.loose_files.append(d)
            continue
        if not (d / "state.json").is_file():
            plan.kept.append(f"{d.name}: pasta sem state.json (não é tarefa)")
            continue
        try:
            t = Task.load(d)
        except Exception as exc:  # noqa: BLE001 - estado corrompido: não apaga
            plan.kept.append(f"{d.name}: state.json ilegível ({exc})")
            continue
        wt = Path(t.worktree) if t.worktree else None
        if (t.status not in CLEANABLE or t.lock_owner()
                or (before and (t.updated_at or t.id)[:10] >= before.isoformat())):
            if wt:
                active_worktrees.add(str(wt).lower())
            if t.branch:
                active_branches.add(t.branch)
            continue
        if git and wt and wt.exists():
            if not _worktree_clean(wt):
                plan.kept.append(f"{t.id}: cópia de trabalho com alterações pendentes ({wt})")
                active_worktrees.add(str(wt).lower())
                continue
            plan.worktrees.append(wt)
        if git and branches and t.branch and t.branch != base and t.branch not in plan.branches:
            if gitutils.is_merged(project.repo, t.branch, base):
                plan.branches.append(t.branch)
            elif gitutils.branch_exists(project.repo, t.branch):
                plan.kept.append(f"{t.id}: branch {t.branch} não integrada em {base} (mantida)")
        plan.tasks.append(t)
    # Branch usada por uma tarefa que fica (ex.: tarefa nova continuando uma branch antiga) não sai.
    for b in [b for b in plan.branches if b in active_branches]:
        plan.branches.remove(b)
        plan.kept.append(f"branch {b}: usada por uma tarefa ativa (mantida)")
    # Worktrees órfãs dentro da pasta de worktrees do projeto (tarefa já apagada ou sem registro).
    if git and project.worktrees_dir:
        wroot = Path(project.worktrees_dir)
        planned = {str(w).lower() for w in plan.worktrees}
        for w in gitutils.worktree_paths(project.repo):
            key = str(w).lower()
            if key in planned or key in active_worktrees:
                continue
            try:
                w.relative_to(wroot)
            except ValueError:
                continue
            if not (tdir / w.name).exists() and w.exists() and _worktree_clean(w):
                branch = gitutils._git(w, "branch", "--show-current", check=False).stdout.strip()
                if branch and not gitutils.is_merged(project.repo, branch, base):
                    plan.kept.append(f"worktree órfã {w}: branch {branch} não integrada (mantida)")
                    continue
                plan.worktrees.append(w)
                if (branches and branch and branch != base and branch not in plan.branches
                        and branch not in active_branches):
                    plan.branches.append(branch)
    return plan


def _prune_batches(project: Project, removed: set[str]) -> list[str]:
    changed = []
    bdir = project.dir / "batches"
    if not bdir.is_dir() or not removed:
        return changed
    for f in sorted(bdir.glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        ids = data.get("tasks") or []
        left = [i for i in ids if i not in removed]
        if len(left) == len(ids):
            continue
        if left:
            data["tasks"] = left
            f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            changed.append(f"{f.name}: {len(ids) - len(left)} tarefa(s) removida(s)")
        else:
            f.unlink()
            changed.append(f"{f.name}: lote vazio apagado")
    return changed


def apply_cleanup(project: Project, plan: Plan, log=print) -> int:
    """Executa o plano. Devolve o número de problemas (itens que não puderam ser apagados)."""
    problems = 0
    failed_worktrees: set[str] = set()
    for w in plan.worktrees:
        ok, err = gitutils.worktree_remove(project.repo, w)
        if ok:
            log(f"  worktree removida: {w}")
        else:
            problems += 1
            failed_worktrees.add(str(w).lower())
            log(f"  ERRO ao remover worktree {w}: {err}")
    for b in plan.branches:
        ok, err = gitutils.branch_delete(project.repo, b)
        if ok:
            log(f"  branch apagada: {b}")
        else:
            problems += 1
            log(f"  branch mantida {b}: {err}")
    removed: set[str] = set()
    for t in plan.tasks:
        if t.worktree and str(Path(t.worktree)).lower() in failed_worktrees:
            log(f"  tarefa mantida (worktree não removida): {t.id}")
            continue
        shutil.rmtree(t.dir, ignore_errors=True)
        if t.dir.exists():
            problems += 1
            log(f"  ERRO: não consegui apagar {t.dir}")
        else:
            removed.add(t.id)
    for f in plan.loose_files:
        try:
            f.unlink()
        except OSError as exc:
            problems += 1
            log(f"  ERRO ao apagar {f}: {exc}")
    for line in _prune_batches(project, removed):
        log(f"  lote {line}")
    log(f"  {len(removed)} tarefa(s) e {len(plan.loose_files)} arquivo(s) solto(s) apagados.")
    return problems
