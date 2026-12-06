"""Handoff manual: gera o prompt em arquivo e espera você colar a resposta.

Útil quando o agente só está disponível pela interface web (ex.: Claude web)
ou quando a CLI não está instalada. O fluxo continua organizado: prompt e
resposta ficam salvos em tasks/<id>/handoff/.
"""

from __future__ import annotations

from pathlib import Path

from ..ui import open_in_vscode
from .base import Backend, NeedsHuman, RunRequest


class ManualBackend(Backend):
    def _consume(self, resp: Path) -> str | None:
        if not resp.exists():
            return None
        text = resp.read_text(encoding="utf-8").strip()
        if not text:
            return None
        n = 1
        while (archived := resp.with_name(f"{resp.stem}.{n}.md")).exists():
            n += 1
        resp.rename(archived)  # evita reaproveitar a mesma resposta numa próxima rodada
        return text

    def run(self, req: RunRequest) -> str:
        hdir = req.task_dir / "handoff"
        hdir.mkdir(exist_ok=True)
        prompt_file = hdir / f"{req.step_id}_prompt.md"
        resp_file = hdir / f"{req.step_id}_response.md"

        # Retomada: a resposta já foi colada enquanto a tarefa estava pausada.
        if prompt_file.exists() and (text := self._consume(resp_file)):
            return text

        prompt_file.write_text(req.prompt, encoding="utf-8")
        if not resp_file.exists():
            resp_file.write_text("", encoding="utf-8")

        # Interface web: a página mostra o prompt e recebe a resposta colada.
        handoff = getattr(self.console, "manual_handoff", None)
        if handoff is not None:
            if handoff(req.role, req.mode, prompt_file, resp_file, req.cwd) == "pause":
                raise NeedsHuman(f"aguardando resposta manual em {resp_file}")
            text = self._consume(resp_file)
            if text:
                return text
            raise NeedsHuman(f"resposta manual vazia em {resp_file}")

        where = "o agente de sua escolha" if req.mode == "read_only" else "o agente executor (ex.: Codex na extensão do VS Code)"
        msg = (
            f"Handoff manual para o papel '{req.role}'.\n"
            f"  1. Abra {prompt_file}\n"
            f"  2. Envie o conteúdo para {where}\n"
            + (f"     (o agente deve trabalhar no repositório: {req.cwd})\n" if req.mode == "write" else "")
            + f"  3. Cole a resposta em {resp_file} e salve"
        )
        self.console.warn(msg)
        if self.cfg.get("open_in_vscode", True):
            open_in_vscode([prompt_file, resp_file])

        if not self.console.interactive:
            raise NeedsHuman(f"aguardando resposta manual em {resp_file}")

        while True:
            choice = self.console.ask("Pressione Enter quando a resposta estiver salva (ou 'p' para pausar) >").lower()
            if choice in ("p", "pausar"):
                raise NeedsHuman(f"aguardando resposta manual em {resp_file}")
            text = self._consume(resp_file)
            if text:
                return text
            self.console.warn(f"{resp_file.name} ainda está vazio.")
