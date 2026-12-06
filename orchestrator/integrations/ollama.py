"""Ollama (modelo local, ex.: Qwen) via API HTTP. Somente texto: não altera arquivos."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from .base import Backend, BackendError, RunRequest


class OllamaBackend(Backend):
    @property
    def url(self) -> str:
        return str(self.cfg.get("url", "http://localhost:11434")).rstrip("/")

    @property
    def model(self) -> str:
        return str(self.cfg.get("model", "qwen2.5-coder:7b"))

    def available(self) -> tuple[bool, str]:
        try:
            with urllib.request.urlopen(f"{self.url}/api/tags", timeout=3) as resp:
                tags = json.load(resp)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return False, f"Ollama não respondeu em {self.url} ({exc})"
        names = {m.get("name") for m in tags.get("models", [])}
        if self.model not in names and f"{self.model}:latest" not in names:
            return False, f"modelo '{self.model}' não instalado (rode: ollama pull {self.model})"
        return True, f"{self.url} / {self.model}"

    def run(self, req: RunRequest) -> str:
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": req.prompt}],
            "stream": False,
            "options": {"num_ctx": int(self.cfg.get("num_ctx", 8192))},
            # Mantém o modelo carregado entre etapas: no Windows o carregamento
            # passa o modelo inteiro pela RAM e pode falhar com pouca memória livre.
            "keep_alive": self.cfg.get("keep_alive", "30m"),
        }
        data = json.dumps(payload).encode("utf-8")
        attempts = max(1, int(self.cfg.get("retries", 1)) + 1)
        last_error = ""
        for attempt in range(1, attempts + 1):
            request = urllib.request.Request(f"{self.url}/api/chat", data=data, headers={"Content-Type": "application/json"})
            self.console.info(f"aguardando {self.model}..." + (f" (tentativa {attempt})" if attempt > 1 else ""))
            try:
                with urllib.request.urlopen(request, timeout=int(self.cfg.get("timeout", 900))) as resp:
                    body = json.load(resp)
                return (body.get("message") or {}).get("content", "").strip()
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:300]
                last_error = f"HTTP {exc.code}: {detail}"
                if exc.code != 500:
                    break
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_error = str(exc)
                break
        raise BackendError(
            f"erro ao chamar Ollama ({last_error}). Se for falta de memória ao carregar o modelo, "
            "feche programas pesados (Unity, navegador) ou reduza num_ctx no config.yaml e retome a tarefa."
        )
