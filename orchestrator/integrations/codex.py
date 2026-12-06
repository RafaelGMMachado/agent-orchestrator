"""Codex CLI (`codex exec`). Requer o Codex instalado e autenticado."""

from __future__ import annotations

from .base import BackendError, CLIBackend, RunRequest


class CodexBackend(CLIBackend):
    def run(self, req: RunRequest) -> str:
        handoff = req.task_dir / "handoff"
        handoff.mkdir(exist_ok=True)
        last_msg = handoff / f"{req.step_id}_codex_last_message.md"
        if last_msg.exists():
            last_msg.unlink()

        cmd = list(self.cfg.get("command") or ["codex", "exec"])
        if self.cfg.get("model"):
            cmd += ["--model", str(self.cfg["model"])]
        # Sem isso o Codex pode rodar com raciocínio "none" (respostas rasas em tarefas grandes).
        if self.cfg.get("reasoning_effort"):
            cmd += ["-c", f"model_reasoning_effort={self.cfg['reasoning_effort']}"]
        cmd += self.mode_args(req.mode)
        cmd += ["--cd", str(req.cwd), "--output-last-message", str(last_msg), "-"]  # "-" = prompt via stdin

        rc, out = self.exec(cmd, req.prompt, req.cwd, req.timeout or self.cfg.get("timeout"), env=req.env)
        if rc != 0:
            if "model is not supported" in out or "is not supported when using Codex" in out:
                model = self.cfg.get("model") or "(padrão do servidor)"
                raise BackendError(
                    f"o modelo {model} não é permitido na sua conta do Codex. Ajuste 'backends.codex.model' no "
                    "config.yaml para um modelo disponível no seu plano (ex.: o que aparece em 'codex' > /model) e retome."
                )
            raise BackendError(f"codex terminou com código {rc}: {out.strip()[-1500:]}")
        if last_msg.exists() and last_msg.read_text(encoding="utf-8").strip():
            return last_msg.read_text(encoding="utf-8").strip()
        return out.strip()
