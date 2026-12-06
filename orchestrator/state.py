"""Estado de uma tarefa: JSON (máquina) + Markdown (humano).

Cada tarefa vive em projects/<Projeto>/tasks/<task_id>/:
    state.json   estado completo, permite pausar e retomar
    log.md       linha do tempo legível
    *.md         artefatos (plano, implementação, testes, revisão, relatório)
    handoff/     prompts/respostas de handoff manual
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path


def pid_alive(pid: int) -> bool:
    """Indica se o processo existe (sem enviar sinal: no Windows, os.kill encerraria o processo)."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def slugify(text: str, max_len: int = 40) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return text[:max_len].rstrip("-") or "tarefa"


@dataclass
class Task:
    id: str
    project: str
    workflow: str
    request: str
    status: str = "new"  # new | running | paused | done | failed | cancelled
    current_step: str | None = None
    visits: dict = field(default_factory=dict)
    history: list = field(default_factory=list)
    artifacts: dict = field(default_factory=dict)  # nome -> arquivo
    feedback: dict = field(default_factory=dict)  # step_id -> feedback humano
    last_failure: str = ""
    pause_reason: str = ""  # por que a tarefa pausou (mostrado na interface)
    branch: str | None = None
    base_branch: str | None = None
    base_commit: str | None = None
    merged: bool = False
    worktree: str = ""  # cópia de trabalho própria da tarefa (git worktree); vazio = usa o repositório
    dry_run: bool = False
    # ---- opcionais (tarefas antigas carregam com os padrões)
    params: dict = field(default_factory=dict)  # dados estruturados da tarefa (ex.: função PS2, modo, agentes)
    validation: dict = field(default_factory=dict)  # resultado dos verificadores determinísticos (separado da IA)
    batch: str = ""  # lote de origem, se houver
    created_at: str = field(default_factory=now)
    updated_at: str = field(default_factory=now)
    dir: Path | None = field(default=None, repr=False, compare=False)

    # ------------------------------------------------------------------ io
    @classmethod
    def create(cls, tasks_root: Path, project: str, workflow: str, request: str, dry_run: bool = False,
               task_id: str | None = None, params: dict | None = None, batch: str = "") -> "Task":
        task_id = task_id or f"{datetime.now():%Y%m%d-%H%M%S}-{slugify(request)}"
        task = cls(id=task_id, project=project, workflow=workflow, request=request.strip(), dry_run=dry_run,
                   params=dict(params or {}), batch=batch)
        task.dir = Path(tasks_root) / task_id
        task.dir.mkdir(parents=True, exist_ok=False)
        (task.dir / "request.md").write_text(f"# Solicitação\n\n{task.request}\n", encoding="utf-8")
        task.artifacts["request"] = "request.md"
        task.log("-", "created", f"Tarefa criada (workflow {workflow})")
        return task

    @classmethod
    def load(cls, task_dir: Path) -> "Task":
        path = Path(task_dir) / "state.json"
        for attempt in range(20):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                break
            except (PermissionError, json.JSONDecodeError):
                if attempt == 19:
                    raise
                time.sleep(0.05)
        data.pop("dir", None)
        known = {f for f in cls.__dataclass_fields__}
        task = cls(**{k: v for k, v in data.items() if k in known})
        task.dir = Path(task_dir)
        return task

    def save(self) -> None:
        self.updated_at = now()
        data = asdict(self)
        data.pop("dir", None)
        tmp = self.dir / "state.json.tmp"
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        # No Windows, replace falha se outro leitor (ex.: a interface web) estiver
        # com o arquivo aberto naquele instante: tenta de novo.
        for attempt in range(20):
            try:
                tmp.replace(self.dir / "state.json")
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.05)

    # --------------------------------------------------------------- trava
    # Impede que terminal e interface web executem a mesma tarefa ao mesmo tempo.
    @property
    def _lock_path(self) -> Path:
        return self.dir / ".lock"

    def lock_owner(self) -> int | None:
        """PID do processo vivo que está executando a tarefa, se houver."""
        try:
            pid = int(json.loads(self._lock_path.read_text(encoding="utf-8")).get("pid", 0))
        except (OSError, ValueError, AttributeError):
            return None
        return pid if pid_alive(pid) else None

    def acquire_lock(self) -> bool:
        owner = self.lock_owner()
        if owner and owner != os.getpid():
            return False
        self._lock_path.write_text(json.dumps({"pid": os.getpid(), "since": now()}), encoding="utf-8")
        return True

    def release_lock(self) -> None:
        try:
            if json.loads(self._lock_path.read_text(encoding="utf-8")).get("pid") == os.getpid():
                self._lock_path.unlink()
        except (OSError, ValueError):
            pass

    # ------------------------------------------------------------ controle
    # Pedido de pausa/cancelamento vindo de outro processo ou thread (CLI "pause"/"cancel", interface web).
    # O motor confere entre uma etapa e outra: a etapa em andamento termina e o estado fica consistente.
    @property
    def _control_path(self) -> Path:
        return self.dir / ".control"

    def request_control(self, action: str) -> None:
        if action not in ("pause", "cancel"):
            raise ValueError(f"ação de controle inválida: {action}")
        self._control_path.write_text(json.dumps({"action": action, "since": now()}), encoding="utf-8")

    def pending_control(self) -> str | None:
        try:
            return json.loads(self._control_path.read_text(encoding="utf-8")).get("action")
        except (OSError, ValueError, AttributeError):
            return None

    def pop_control(self) -> str | None:
        action = self.pending_control()
        if action:
            try:
                self._control_path.unlink()
            except OSError:
                pass
        return action

    # ------------------------------------------------------------- helpers
    def log(self, step: str, event: str, detail: str = "") -> None:
        entry = {"ts": now(), "step": step, "event": event, "detail": detail}
        self.history.append(entry)
        line = f"- `{entry['ts']}` **{step}** — {event}"
        if detail:
            line += f": {detail.splitlines()[0][:200]}"
        with open(self.dir / "log.md", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        self.save()

    def write_artifact(self, name: str, filename: str, text: str) -> Path:
        path = self.dir / filename
        path.write_text(text, encoding="utf-8")
        self.artifacts[name] = filename
        self.save()
        return path

    def read_artifact(self, name: str) -> str:
        filename = self.artifacts.get(name)
        if not filename:
            return ""
        path = self.dir / filename
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def artifact_path(self, name: str) -> Path | None:
        filename = self.artifacts.get(name)
        return self.dir / filename if filename else None
