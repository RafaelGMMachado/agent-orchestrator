"""Claude Code CLI (`claude -p`). Requer o Claude Code instalado e autenticado.

Falhas recuperáveis não descartam o trabalho da rodada:
- limite de uso da conta ("You've hit your 5-hour limit · resets 2:10pm"): espera até o horário
  de liberação (se couber em `limit_max_wait_minutes`) e continua a MESMA sessão com --resume;
- falha de rede/API (ENOTFOUND, sobrecarga...): tenta de novo algumas vezes, também com --resume.
Limites mais longos (ex.: semanal) pausam a tarefa com a causa e o horário de liberação.
"""

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .base import BackendError, CLIBackend, RunRequest

# Avisos do Claude Code no stderr que não explicam a falha e escondiam a causa real no log.
_IGNORED_STDERR = (
    "Denying Bash also turns off the PowerShell tool",
)

_LIMIT_RE = re.compile(r"hit your (?P<kind>[\w\- ]+?) limit\s*[·.\-–]?\s*resets\s+(?P<when>[^()\n]+)", re.I)
_WHEN_RE = re.compile(
    r"(?:(?P<mon>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2}),?\s+)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?",
    re.I,
)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_NETWORK_HINTS = (
    "can't reach the api server", "enotfound", "econnreset", "etimedout", "econnrefused",
    "connection error", "socket hang up", "overloaded", "api error: 5", "fetch failed",
)
# Levels aceitos pelo `claude --effort`; os do Codex (none/minimal) viram "low".
_EFFORTS = {"none": "low", "minimal": "low", "low": "low", "medium": "medium",
            "high": "high", "xhigh": "xhigh", "max": "max"}

CONTINUE_PROMPT = (
    "A execução anterior desta tarefa foi interrompida por um erro externo (limite de uso ou rede). "
    "Continue de onde parou, sem refazer o que já foi feito, e termine entregando a resposta final "
    "COMPLETA no formato pedido na primeira mensagem (ela é salva como artefato da etapa)."
)


def parse_reset_time(when: str, now: datetime) -> datetime | None:
    """'2:10pm', '12:20am', '4pm', 'Nov 20, 12pm' -> próximo instante correspondente (hora local)."""
    m = _WHEN_RE.search(when.strip())
    if not m:
        return None
    hour, minute = int(m["h"]), int(m["m"] or 0)
    ap = (m["ap"] or "").lower()
    if ap == "pm" and hour != 12:
        hour += 12
    elif ap == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    if m["mon"]:
        month = _MONTHS.get(m["mon"][:3].lower())
        if not month:
            return None
        target = datetime(now.year, month, int(m["day"]), hour, minute)
        if target < now - timedelta(days=1):
            target = target.replace(year=now.year + 1)
        return target
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def classify_failure(text: str) -> tuple[str, str, re.Match | None]:
    """-> (tipo, resumo, match). tipo: 'limit' | 'network' | 'other'."""
    m = _LIMIT_RE.search(text)
    if m:
        return "limit", f"limite de uso da conta Claude ({m['kind'].strip()}), libera {m['when'].strip()}", m
    low = text.lower()
    if any(h in low for h in _NETWORK_HINTS):
        return "network", "sem conexão com a API do Claude (rede ou servidor indisponível)", None
    return "other", "", None


def clean_stderr(stderr: str) -> str:
    return "\n".join(l for l in stderr.splitlines() if l.strip() and not any(i in l for i in _IGNORED_STDERR))


class ClaudeBackend(CLIBackend):
    sleep = staticmethod(time.sleep)  # trocável nos testes
    now = staticmethod(datetime.now)

    def base_cmd(self) -> list[str]:
        cmd = list(self.cfg.get("command") or ["claude", "-p", "--output-format", "text"])
        if self.cfg.get("model"):
            cmd += ["--model", str(self.cfg["model"])]
        effort = _EFFORTS.get(str(self.cfg.get("reasoning_effort") or "").lower())
        if effort:
            cmd += ["--effort", effort]
        return cmd

    def account_env(self, base_env: dict) -> dict:
        """Conta escolhida para a tarefa (`account`) -> CLAUDE_CONFIG_DIR da conta. Sem `account`, o
        ambiente fica como está (usa a conta padrão do Claude Code)."""
        account = self.cfg.get("account")
        if not account:
            return base_env
        accounts = self.cfg.get("accounts") or {}
        if account not in accounts:
            opts = ", ".join(accounts) or "nenhuma"
            raise BackendError(f"conta Claude '{account}' não está em backends.claude.accounts (contas: {opts})")
        return {**base_env, "CLAUDE_CONFIG_DIR": str(Path(str(accounts[account])).expanduser())}

    def run(self, req: RunRequest) -> str:
        max_wait = float(self.cfg.get("limit_max_wait_minutes", 330)) * 60
        net_retries = int(self.cfg.get("network_retries", 3))
        net_wait = float(self.cfg.get("network_retry_wait", 60))
        session = str(uuid.uuid4())
        resume = False
        net_failures = 0
        limit_waits = 0
        env = self.account_env(req.env)

        while True:
            cmd = self.base_cmd() + self.mode_args(req.mode)
            cmd += ["--resume", session] if resume else ["--session-id", session]
            prompt = CONTINUE_PROMPT if resume else req.prompt
            rc, out = self.exec(cmd, prompt, req.cwd, req.timeout or self.cfg.get("timeout"), merge_stderr=False, env=env)
            if rc == 0:
                return out.strip()

            stderr = clean_stderr(self.last_stderr)
            raw = (out.strip() + "\n" + stderr).strip()
            kind, summary, match = classify_failure(raw)

            if resume and re.search(r"no conversation found|session .*not found", raw, re.I):
                # A sessão não chegou a ser gravada: recomeça do zero com uma sessão nova.
                self.console.warn("não foi possível continuar a sessão anterior; recomeçando a etapa do zero")
                session, resume = str(uuid.uuid4()), False
                continue

            if kind == "limit":
                reset = parse_reset_time(match["when"], self.now())
                wait = (reset - self.now()).total_seconds() + 120 if reset else None
                if wait is not None and wait <= max_wait and limit_waits < 2:
                    limit_waits += 1
                    self.console.warn(
                        f"{summary}. Aguardando até {reset:%d/%m %H:%M} (+2 min) para continuar a mesma sessão; "
                        "o trabalho desta rodada não é perdido. Ctrl+C interrompe."
                    )
                    self.sleep(max(wait, 0))
                    resume = True
                    continue
                raise BackendError(
                    f"{summary}. Espera longa demais para aguardar aqui; retome a tarefa depois desse horário. "
                    f"[sessão {session}]"
                )

            if kind == "network" and net_failures < net_retries:
                net_failures += 1
                pause = net_wait * net_failures
                self.console.warn(f"{summary}; nova tentativa {net_failures}/{net_retries} em {int(pause)} s, "
                                  "continuando a mesma sessão")
                self.sleep(pause)
                resume = True
                continue

            detail = raw[-1500:] if raw else "(sem mensagem)"
            prefix = f"{summary}: " if summary else ""
            raise BackendError(f"claude terminou com código {rc}: {prefix}{detail}")
