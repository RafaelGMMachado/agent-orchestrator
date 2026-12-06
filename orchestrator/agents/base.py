"""Agente = papel + regras obrigatórias + backend que o executa."""

from __future__ import annotations

import re
from pathlib import Path

from .. import concurrency
from ..integrations import Backend, BackendError, RunRequest


class Agent:
    role = ""
    title = ""
    default_mode = "read_only"
    rules = ""

    def __init__(self, backend: Backend, console, safety: dict | None = None, limits: dict | None = None):
        self.backend = backend
        self.console = console
        self.safety = safety or {}
        # Máximo de chamadas simultâneas por backend (só importa com tarefas em paralelo).
        self.limits = limits or {}

    def build_prompt(self, prompt: str, project) -> str:
        parts = [f"# Papel: {self.title}", "## Regras obrigatórias", self.rules.strip()]
        if project is not None:
            parts += [f"## Projeto: {project.name}"]
            if project.description:
                parts.append(project.description)
            if project.repo:
                parts.append(f"Repositório: {project.repo}")
            if project.protected_paths:
                parts.append(
                    "Caminhos protegidos (não alterar sem autorização humana explícita): "
                    + ", ".join(project.protected_paths)
                )
            if project.docs:
                parts.append(
                    "Documentação do projeto para consultar (leia só as seções ligadas à tarefa; "
                    "use busca em vez de ler documentos longos inteiros): " + ", ".join(project.docs)
                )
            if project.instructions.strip():
                parts += ["## Instruções do projeto", project.instructions.strip()]
        parts += ["---", prompt.strip()]
        return "\n\n".join(parts) + "\n"

    def _guard(self, prompt: str) -> None:
        guard = self.safety.get("sensitive_data_guard") or {}
        if not guard.get("enabled") or self.backend.name in ("mock", "ollama"):
            return
        for pattern in guard.get("patterns") or []:
            if re.search(pattern, prompt):
                raise BackendError(
                    f"prompt bloqueado pelo filtro de dados sensíveis (padrão {pattern!r}). "
                    "Anonimize o conteúdo antes de enviá-lo ao agente."
                )

    def run(self, prompt: str, *, cwd: Path, task_dir: Path, step_id: str, mode: str | None = None, project=None,
            timeout: int | None = None) -> str:
        mode = mode or self.default_mode
        full = self.build_prompt(prompt, project)
        self._guard(full)
        self.console.info(f"{self.title} via {self.backend.label} [{mode}]")
        env = {"PYTHONIOENCODING": "utf-8"}  # scripts Python que o agente rodar escrevem UTF-8 no pipe
        if project is not None and getattr(project, "has_repo", False) and project.repo:
            # Numa worktree, dados fora do git (ex.: local-data/) só existem no repositório principal.
            env["ORQ_MAIN_REPO"] = str(project.repo)
        req = RunRequest(prompt=full, cwd=cwd, mode=mode, task_dir=task_dir, step_id=step_id, role=self.role,
                         env=env, timeout=timeout)
        with concurrency.backend_slot(self.backend.name, self.limits):
            text = self.backend.run(req)
        if not text or not text.strip():
            raise BackendError(f"{self.backend.name} retornou resposta vazia")
        return text.strip() + "\n"
