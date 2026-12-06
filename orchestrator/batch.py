"""Lotes de tarefas: execução serial (padrão, igual à de sempre) ou paralela com isolamento.

Regras de isolamento (iguais na CLI e na interface web):
    read_only   workflow "access: read_only": agentes não escrevem no repositório; cada tarefa só
                escreve na própria pasta (projects/<P>/tasks/<id>/). Pode rodar em paralelo.
    worktree    workflow que escreve, com worktrees_dir configurado FORA do repositório: cada tarefa
                tem a própria cópia de trabalho. Pode rodar em paralelo.
    exclusive   workflow que escreve no próprio repositório (sem worktree): roda sozinha no projeto.
Além disso, duas tarefas com a mesma trava (params.locks: mesma função, mesmo arquivo-fonte ou
"resource_locks" do workflow) nunca rodam ao mesmo tempo.
"""

from __future__ import annotations

import json
import os
import threading
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from . import config as cfgmod
from .config import ConfigError, Project
from .state import Task
from .templating import render
from .ui import Console

_print_lock = threading.Lock()


# ================================================================= isolamento
@dataclass
class TaskSlot:
    task_id: str
    project: str
    isolation: str
    locks: set = field(default_factory=set)


def _inside(child: Path, parent: Path) -> bool:
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def isolation_of(project: Project, workflow: dict) -> str:
    if workflow.get("access") == "read_only":
        return "read_only"
    if project.worktrees_dir and project.repo and not _inside(Path(project.worktrees_dir), project.repo):
        return "worktree"
    return "exclusive"


def slot_for(task: Task, project: Project, workflow: dict) -> TaskSlot:
    locks = set(task.params.get("locks") or [])
    ctx = {"task": {"id": task.id, "params": task.params}, "project": {"name": project.name, "vars": project.vars}}
    for lock in workflow.get("resource_locks") or []:
        value = render(str(lock), ctx).strip()
        if value:
            locks.add(value)
    return TaskSlot(task.id, task.project, isolation_of(project, workflow), locks)


def conflict(candidate: TaskSlot, running: list[TaskSlot], max_tasks: int) -> str | None:
    """Motivo pelo qual a tarefa não pode começar agora (None = pode)."""
    same = [r for r in running if r.project == candidate.project]
    if not same:
        return None
    if max_tasks <= 1:
        return f"o projeto {candidate.project} roda uma tarefa por vez ({same[0].task_id} em execução)"
    if len(same) >= max_tasks:
        return f"limite de {max_tasks} tarefa(s) em paralelo no projeto {candidate.project}"
    if candidate.isolation == "exclusive" or any(r.isolation == "exclusive" for r in same):
        return ("tarefa que escreve no repositório sem worktree roda sozinha no projeto "
                "(configure worktrees_dir fora do repositório para paralelizar)")
    shared = candidate.locks & set().union(*(r.locks for r in same))
    if shared:
        return f"recurso em uso por outra tarefa: {', '.join(sorted(shared))}"
    return None


# ================================================================= console
class PrefixConsole(Console):
    """Console de uma tarefa num lote paralelo: nunca pergunta (pausa) e prefixa as linhas com a tarefa."""

    def __init__(self, tag: str, auto_approve: bool = False, approve_critical: bool = False):
        super().__init__(interactive=False, auto_approve=auto_approve, color=False, quiet_stream=True,
                         approve_critical=approve_critical)
        self.tag = tag

    def _out(self, text: str) -> None:
        with _print_lock:
            for line in (text or "").splitlines() or [""]:
                print(f"[{self.tag}] {line}", flush=True)

    def header(self, text: str) -> None:
        self._out(f"=== {text} ===")

    def step(self, step: dict, visit: int) -> None:
        self._out(f">> [{step['type']}] {step.get('title') or step['id']}" + (f" (rodada {visit})" if visit > 1 else ""))

    def info(self, text: str) -> None:
        self._out(text)

    def success(self, text: str) -> None:
        self._out(f"OK  {text}")

    def warn(self, text: str) -> None:
        self._out(f"!!  {text}")

    def error(self, text: str) -> None:
        self._out(f"XX  {text}")

    def ask_approval(self, message, critical=False, files=None, allow_close=False, labels=None):
        if self.auto_approve and not critical:
            return super().ask_approval(message, critical, files, allow_close, labels)
        if self.approve_critical:
            return super().ask_approval(message, critical, files, allow_close, labels)
        self._out(("[APROVAÇÃO HUMANA OBRIGATÓRIA] " if critical else "[APROVAÇÃO] ")
                  + message.strip().splitlines()[0] + " -> tarefa pausada; retome com: python main.py resume ID")
        from .ui import Decision
        return Decision("pause", "aguardando decisão humana")


# ================================================================= manifestos
def list_batches(root: Path, project: str | None = None) -> list[dict]:
    out = []
    for f in sorted((Path(root) / "projects").glob(f"{project or '*'}/batches/*.json")):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda b: b.get("created_at", ""))


def load_batch(root: Path, ref: str, project: str | None = None) -> dict:
    batches = list_batches(root, project)
    if not batches:
        raise ConfigError("Nenhum lote encontrado" + (f" no projeto {project}" if project else "") + ".")
    if ref == "last":
        return batches[-1]
    matches = [b for b in batches if b["id"] == ref] or [b for b in batches if b["id"].startswith(ref)]
    if len(matches) != 1:
        raise ConfigError(f"Lote '{ref}' {'ambíguo' if matches else 'não encontrado'}.")
    return matches[0]


def batch_tasks(root: Path, batch: dict) -> list[Task]:
    project = cfgmod.load_project(batch["project"], root)
    tasks = []
    for tid in batch["tasks"]:
        d = project.tasks_dir / tid
        if (d / "state.json").exists():
            tasks.append(Task.load(d))
    return tasks


RUNNABLE = ("new", "paused", "running")


# ================================================================= execução
def fresh_task(task: Task) -> Task | None:
    """Relê a tarefa do disco antes de iniciá-la. None se ela já terminou ou se outro processo
    (outro lote, a interface web, um 'resume') a está executando: assim dois lotes podem
    compartilhar as mesmas tarefas sem rodar nenhuma duas vezes."""
    try:
        current = Task.load(task.dir)
    except Exception:
        return None
    if current.status not in RUNNABLE:
        return None
    owner = current.lock_owner()
    if owner and owner != os.getpid():
        return None
    return current


def parse_backends(spec: str | None) -> dict[str, int]:
    """'codex:3,claude:2' -> {'codex': 3, 'claude': 2}. Vazio -> {} (sem divisão)."""
    out: dict[str, int] = {}
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, _, num = part.partition(":")
        name = name.strip()
        try:
            n = int(num) if num.strip() else 1
        except ValueError:
            raise ConfigError(f"--backends: quantidade inválida em '{part}' (use nome:N, ex.: codex:3,claude:2)")
        if not name or n < 1:
            raise ConfigError(f"--backends: item inválido '{part}' (use nome:N, ex.: codex:3,claude:2)")
        out[name] = n
    return out


def assign_backend(task: Task, role: str, backends: dict[str, int], in_use: dict[str, int]) -> str | None:
    """Escolhe o backend do papel para a tarefa, respeitando as vagas de cada um. Uma tarefa que já
    recebeu backend num lote anterior continua nele (se ainda estiver na divisão). None = sem vaga agora."""
    agents = task.params.get("agents") or {}
    current = (agents.get(role) or {}).get("backend") if isinstance(agents.get(role), dict) else None
    if current in backends:
        return current if in_use.get(current, 0) < backends[current] else None
    free = [(backends[b] - in_use.get(b, 0), b) for b in backends if in_use.get(b, 0) < backends[b]]
    if not free:
        return None
    return max(free)[1]


def _set_backend(task: Task, role: str, backend: str) -> None:
    agents = dict(task.params.get("agents") or {})
    entry = dict(agents.get(role) or {})
    if entry.get("backend") != backend:
        entry["backend"] = backend
        agents[role] = entry
        task.params["agents"] = agents
        task.log(task.current_step or "-", "backend", f"{role} -> {backend} (divisão do lote)")
        task.save()


def run_batch(root: Path, tasks: list[Task], runner, *, parallel: int = 1, console: Console | None = None,
              auto_approve: bool = False, approve_critical: bool = False, log=print,
              backends: dict[str, int] | None = None, role: str = "developer") -> dict[str, str]:
    """Executa as tarefas pendentes. parallel=1: uma por vez, com o console normal (comportamento de sempre).
    parallel>1: threads com PrefixConsole, respeitando o limite do projeto e as regras de isolamento.
    backends={'codex': 3, 'claude': 2}: divide as tarefas entre backends para o papel `role`, com no
    máximo N tarefas simultâneas em cada um (o paralelismo padrão vira a soma).
    Cada tarefa é relida do disco antes de começar (ver fresh_task).
    runner(root, task, console) -> status final (o mesmo usado por 'run' e 'resume')."""
    backends = dict(backends or {})
    pending = [t for t in tasks if t.status in RUNNABLE]
    results: dict[str, str] = {t.id: t.status for t in tasks if t.status not in RUNNABLE}
    if not pending:
        log("Nenhuma tarefa pendente no lote.")
        return results
    if backends:
        parallel = max(parallel, sum(backends.values())) if parallel <= 1 else parallel
    projects = {name: cfgmod.load_project(name, root) for name in {t.project for t in pending}}
    limit = min([parallel] + [p.max_parallel_tasks for p in projects.values()])
    if parallel > limit:
        log(f"Paralelismo pedido ({parallel}) acima do permitido pelo projeto (parallel.max_tasks = {limit}): "
            f"usando {limit}.")
    if limit <= 1:
        for t in pending:
            fresh = fresh_task(t)
            if fresh is None:
                results[t.id] = Task.load(t.dir).status if (t.dir / "state.json").exists() else t.status
                log(f"Tarefa {t.id}: já tratada por outro processo; pulando.")
                continue
            t = fresh
            if backends:
                chosen = assign_backend(t, role, backends, {}) or next(iter(backends))
                _set_backend(t, role, chosen)
            try:
                results[t.id] = runner(root, t, console or Console(interactive=False, auto_approve=auto_approve))
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # uma tarefa com erro não derruba o lote
                log(f"Tarefa {t.id}: erro {exc}")
                results[t.id] = "error"
        return results

    slots = {}
    for t in pending:
        project = projects[t.project]
        slots[t.id] = slot_for(t, project, cfgmod.load_workflow(t.workflow, root))
    cond = threading.Condition()
    running: dict[str, TaskSlot] = {}
    running_backend: dict[str, str] = {}
    queue = list(pending)

    def in_use() -> dict[str, int]:
        counts: dict[str, int] = {}
        for b in running_backend.values():
            counts[b] = counts.get(b, 0) + 1
        return counts

    def work(task: Task, console_: Console) -> None:
        status = "error"
        try:
            status = runner(root, task, console_)
        except Exception as exc:  # registra e pausa, sem afetar as outras tarefas
            console_.error(f"falha inesperada: {exc}")
            console_.stream(traceback.format_exc())
            try:
                task.status = "paused"
                task.pause_reason = f"erro: {exc}"
                task.log(task.current_step or "-", "error", str(exc))
            except Exception:
                pass
            status = "paused"
        finally:
            with cond:
                results[task.id] = status
                running.pop(task.id, None)
                running_backend.pop(task.id, None)
                cond.notify_all()

    threads = []
    with cond:
        while queue or running:
            started = True
            while started and len(running) < limit:
                started = False
                for task in list(queue):
                    if conflict(slots[task.id], list(running.values()), limit) is not None:
                        continue
                    fresh = fresh_task(task)
                    if fresh is None:
                        queue.remove(task)
                        try:
                            results[task.id] = Task.load(task.dir).status
                        except Exception:
                            results[task.id] = task.status
                        log(f"Tarefa {task.id}: já tratada por outro processo; pulando.")
                        started = True
                        break
                    chosen = None
                    if backends:
                        chosen = assign_backend(fresh, role, backends, in_use())
                        if chosen is None:
                            continue  # sem vaga no backend desta tarefa agora
                        _set_backend(fresh, role, chosen)
                    queue.remove(task)
                    running[task.id] = slots[task.id]
                    if chosen:
                        running_backend[task.id] = chosen
                    tag = task.id.split("-", 2)[-1][:28]
                    th = threading.Thread(target=work, name=f"lote-{task.id}", daemon=True,
                                          args=(fresh, PrefixConsole(tag, auto_approve, approve_critical)))
                    threads.append(th)
                    th.start()
                    started = True
                    break
            if queue or running:
                cond.wait(timeout=0.5)
    for th in threads:
        th.join(timeout=5)
    return results


def summarize(root: Path, tasks: list[Task]) -> list[str]:
    lines = [f"{'status':<10} {'etapa':<14} {'IA (revisão)':<14} {'validação':<16} {'bytes':<10} tarefa"]
    from .workflow import parse_verdict

    for t in tasks:
        t = Task.load(t.dir)
        review = t.read_artifact("review")
        verdict = {True: "aprovada", False: "reprovada", None: "-"}[parse_verdict(review) if review else None]
        v = t.validation or {}
        bm = {True: "idêntico", False: "DIVERGE", None: "-"}[v.get("byte_match")]
        lines.append(f"{t.status:<10} {t.current_step or '-':<14} {verdict:<14} {v.get('status', '-'):<16} "
                     f"{bm:<10} {t.id}")
    return lines
