"""Interface comum dos backends (a forma como cada IA é acionada)."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path


class BackendError(RuntimeError):
    """Falha ao executar um agente (CLI ausente, erro, timeout...)."""


class NeedsHuman(Exception):
    """O fluxo precisa de uma ação humana; a tarefa é pausada e pode ser retomada."""


@dataclass
class RunRequest:
    prompt: str
    cwd: Path
    mode: str  # "read_only" | "write"
    task_dir: Path
    step_id: str
    role: str
    env: dict = field(default_factory=dict)  # variáveis extras para a CLI (ex.: ORQ_MAIN_REPO)
    timeout: int | None = None  # segundos; None = o timeout do backend (config.yaml)


class Backend:
    name = "base"

    def __init__(self, name: str, cfg: dict, console, role: str):
        self.name = name
        self.cfg = cfg or {}
        self.console = console
        self.role = role

    @property
    def label(self) -> str:
        model = self.cfg.get("model")
        text = f"{self.name} ({model})" if model else self.name
        account = self.cfg.get("account")  # só o backend Claude usa contas
        return f"{text} [conta {account}]" if account else text

    def available(self) -> tuple[bool, str]:
        return True, "ok"

    def run(self, req: RunRequest) -> str:  # pragma: no cover - interface
        raise NotImplementedError


class CLIBackend(Backend):
    """Backend que executa uma CLI, envia o prompt via stdin e transmite a saída."""

    def executable(self) -> str:
        return (self.cfg.get("command") or [self.name])[0]

    def available(self) -> tuple[bool, str]:
        exe = shutil.which(self.executable())
        return (True, exe) if exe else (False, f"'{self.executable()}' não encontrado no PATH")

    def mode_args(self, mode: str) -> list[str]:
        key = "write_args" if mode == "write" else "read_only_args"
        return list(self.cfg.get(key) or [])

    def exec(self, cmd: list[str], prompt: str, cwd: Path, timeout: int | None,
             merge_stderr: bool = True, env: dict | None = None) -> tuple[int, str]:
        """Executa a CLI. Com merge_stderr=False, o stderr (avisos) é mostrado no
        console e guardado em self.last_stderr, mas fica fora do texto retornado."""
        exe = shutil.which(cmd[0]) or cmd[0]
        self.last_stderr = ""
        try:
            proc = subprocess.Popen(
                [exe, *cmd[1:]],
                cwd=str(cwd),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, **(env or {})},
            )
        except OSError as exc:
            raise BackendError(f"não foi possível iniciar {cmd[0]}: {exc}") from exc

        def feed() -> None:
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        lines: list[str] = []
        err_lines: list[str] = []

        def read(stream, sink: list[str], prefix: str = "") -> None:
            for line in stream:
                sink.append(line)
                self.console.stream(prefix + line)

        threads = [threading.Thread(target=feed, daemon=True),
                   threading.Thread(target=read, args=(proc.stdout, lines), daemon=True)]
        if not merge_stderr:
            threads.append(threading.Thread(target=read, args=(proc.stderr, err_lines, "[stderr] "), daemon=True))
        for th in threads:
            th.start()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise BackendError(f"{self.name} excedeu o timeout de {timeout}s")
        for th in threads[1:]:
            th.join(10)
        self.last_stderr = "".join(err_lines)
        return proc.returncode, "".join(lines)
