"""Motor de workflow: executa etapas definidas em YAML, com estado persistente.

Cada etapa é um "nó" com um handler (agent, approval, command, git_branch,
report, merge) que recebe a etapa e devolve um StepResult. O estado da tarefa
fica em state.json, então qualquer pausa pode ser retomada. Essa separação
(nós puros + estado serializável + arestas next/on_fail/on_reject) é a mesma
de um grafo LangGraph, o que facilita a migração futura.
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import concurrency, gitutils
from .encoding_guard import find_mojibake
from .agents import create_agent
from .config import ConfigError, Project, _deep_merge, validate_config
from .integrations import BackendError, NeedsHuman
from .state import Task
from .templating import render, truncate
from .ui import Console

VERDICT_RE = re.compile(r"VEREDITO\s*:\s*\**\s*(APROVADO|ALTERA[CÇ][OÕ]ES[_ ]NECESS[AÁ]RIAS)", re.IGNORECASE)
# Marca, no feedback da tarefa, a etapa de escrita que pausou nas barreiras pós-escrita.
PENDING_AFTER_WRITE = "_pending_after_write"
ARCH_RE = re.compile(r"ARQUITETURA_ALTERADA\s*:\s*\**\s*(SIM|N[AÃ]O)", re.IGNORECASE)


@dataclass
class StepResult:
    status: str  # ok | fail | pause | abort
    message: str = ""
    jump: str | None = None


def parse_verdict(text: str) -> bool | None:
    matches = VERDICT_RE.findall(text or "")
    if not matches:
        return None
    return matches[-1].upper() == "APROVADO"


def architecture_changed(text: str) -> bool:
    matches = ARCH_RE.findall(text or "")
    return bool(matches) and matches[-1].upper() == "SIM"


def apply_task_agents(cfg: dict, task_agents: dict) -> dict:
    """Agentes da tarefa (params.agents) sobre a configuração. Se a tarefa troca o backend de um papel
    (ex.: divisão do lote com --backends claude:1,codex:1), as opções do papel no config.yaml (model,
    reasoning_effort...) eram do OUTRO backend e não valem: o papel recomeça só com o fallback (o backend
    original) e o que a tarefa definiu. Sem isso, o Codex recebia `--model sonnet`."""
    out = _deep_merge(cfg, {})
    agents = out.setdefault("agents", {})
    for role, entry in (task_agents or {}).items():
        base = agents.get(role) or {}
        if isinstance(entry, dict) and entry.get("backend") and entry["backend"] != base.get("backend"):
            fresh = {"fallback": base.get("backend") or base.get("fallback") or "manual"}
            fresh.update(entry)
            agents[role] = fresh
        else:
            agents[role] = _deep_merge(base, entry) if isinstance(entry, dict) else entry
    return out


class Engine:
    def __init__(self, cfg: dict, project: Project, workflow: dict, task: Task, console: Console):
        # Agentes escolhidos para esta tarefa (ex.: analista e revisor de um lote). Sem params.agents,
        # a configuração é exatamente a de antes.
        task_agents = (task.params or {}).get("agents") if task is not None else None
        if task_agents:
            cfg = apply_task_agents(cfg, task_agents)
            try:
                validate_config(cfg)
            except ConfigError as exc:
                raise ConfigError(f"agentes da tarefa {task.id}: {exc}") from exc
        self.cfg = cfg
        self.project = project
        self.workflow = workflow
        self.task = task
        self.console = console
        self.dry_run = task.dry_run
        self.steps: list[dict] = workflow["steps"]
        self.by_id = {s["id"]: s for s in self.steps}
        self.handlers = {
            "agent": self._step_agent,
            "approval": self._step_approval,
            "command": self._step_command,
            "git_branch": self._step_git_branch,
            "report": self._step_report,
            "merge": self._step_merge,
        }
        # Tipos de etapa da análise de funções (aditivos; import tardio evita import circular).
        from . import function_analysis

        for kind, fn in function_analysis.HANDLERS.items():
            self.handlers[kind] = (lambda f: lambda step: f(self, step))(fn)
        if workflow.get("access") == "read_only":
            # Workflow somente leitura: agentes nunca escrevem e o repositório é conferido antes/depois.
            for kind in ("agent", "command", "verify"):
                inner = self.handlers[kind]
                self.handlers[kind] = (lambda h: lambda step: function_analysis.guarded_read_only(self, step, h))(inner)
        self._agents: dict = {}

    # ================================================================ loop
    @property
    def git_enabled(self) -> bool:
        return not self.dry_run and self.project.has_repo and gitutils.is_repo(self.project.repo)

    @property
    def task_repo(self) -> Path:
        """Onde a tarefa trabalha: a cópia própria (worktree) ou o repositório do projeto."""
        return Path(self.task.worktree) if self.task.worktree else self.project.repo

    @property
    def workdir(self) -> Path:
        return self.task_repo if self.project.has_repo else self.task.dir

    def run(self) -> str:
        t = self.task
        if t.status in ("done", "cancelled"):
            self.console.info(f"Tarefa {t.id} já está '{t.status}'.")
            return t.status
        if not t.acquire_lock():
            self.console.error(
                f"A tarefa {t.id} já está em execução em outro processo (PID {t.lock_owner()}), "
                "no terminal ou na interface web. Continue por lá ou encerre aquele processo."
            )
            return t.status
        try:
            return self._run()
        finally:
            t.release_lock()

    def _run(self) -> str:
        t = self.task
        if not self.project.has_repo and not self.dry_run:
            self.console.error(
                f"Projeto '{self.project.name}' sem repositório válido (repo: {self.project.repo or 'vazio'}). "
                f"Configure 'repo' em {self.project.dir / 'project.yaml'} ou use --dry-run."
            )
            t.status = "paused"
            t.save()
            return t.status

        t.status = "running"
        t.pause_reason = ""
        t.save()
        step_id = t.current_step or self.steps[0]["id"]
        max_default = int(self.cfg["engine"].get("max_visits_per_step", 3))

        while step_id and step_id != "end":
            # Pedido de pausa/cancelamento feito de fora (CLI "pause"/"cancel" ou interface), entre etapas.
            control = t.pop_control()
            if control == "pause":
                t.current_step = step_id
                return self._pause("pausa pedida pelo usuário")
            if control == "cancel":
                t.current_step = step_id
                t.status = "cancelled"
                t.log(step_id, "cancelled", "cancelamento pedido pelo usuário")
                self.console.warn("Tarefa cancelada a pedido do usuário (branch/worktree preservadas).")
                return t.status
            step = self.by_id[step_id]
            skip = self._skip_reason(step)
            if skip:
                t.log(step_id, "skipped", skip)
                self.console.info(f"etapa '{step_id}' ignorada: {skip}")
                step_id = step.get("next") or self._next_in_sequence(step_id)
                t.current_step = step_id
                t.save()
                continue
            visits = int(t.visits.get(step_id, 0))
            limit = int(step.get("max_visits", max_default))
            if visits >= limit:
                d = self.console.ask_approval(
                    f"A etapa '{step_id}' já rodou {visits} vez(es) (limite {limit}).\n"
                    "Permitir mais uma rodada do ciclo? (vale para todas as etapas que estão no limite)",
                    critical=True,
                    allow_close=True,
                    labels={"approve": "Permitir mais uma rodada", "reject": "Permitir, com um pedido…",
                            "close": "Encerrar como falha"},
                )
                if d.action == "pause":
                    return self._pause(f"limite de rodadas atingido em '{step_id}'")
                if d.action == "close":
                    t.status = "failed"
                    t.log(step_id, "failed", "limite de rodadas atingido")
                    return t.status
                if d.action == "reject" and (d.feedback or "").strip():
                    self._record_human_request(d.feedback)
                # Uma autorização vale para o ciclo inteiro: todas as etapas no limite ganham +1 rodada,
                # em vez de perguntar de novo a cada etapa (implementar, testar, revisar...).
                for sid, n in list(t.visits.items()):
                    sid_limit = int(self.by_id.get(sid, {}).get("max_visits", max_default))
                    if int(n) >= sid_limit:
                        t.visits[sid] = sid_limit - 1
                visits = int(t.visits.get(step_id, limit - 1))
                t.save()

            t.current_step = step_id
            t.save()
            self.console.step(step, visits + 1)
            try:
                result = self.handlers[step["type"]](step)
            except NeedsHuman as exc:
                result = StepResult("pause", str(exc))
            except (BackendError, gitutils.GitError) as exc:
                result = StepResult("pause", f"erro: {exc}")

            t.log(step_id, result.status, result.message)
            if result.status == "pause":
                return self._pause(result.message)
            if result.status == "abort":
                t.status = "cancelled"
                t.save()
                self.console.warn(f"Tarefa cancelada: {result.message}")
                return t.status

            t.visits[step_id] = visits + 1
            if result.status == "ok":
                if result.message:
                    self.console.success(result.message)
                step_id = result.jump or step.get("next") or self._next_in_sequence(step_id)
            else:
                target = result.jump or step.get("on_fail")
                self.console.warn(result.message or "etapa falhou")
                if not target:
                    t.status = "failed"
                    t.save()
                    self.console.error(f"Etapa '{step_id}' falhou e não há caminho de recuperação.")
                    return t.status
                self.console.info(f"-> voltando para '{target}'")
                step_id = target
            t.current_step = step_id
            t.save()

        t.status = "done"
        t.current_step = None
        t.log("-", "done", "workflow concluído")
        self.console.header(f"Tarefa concluída: {t.id}")
        if "report" in t.artifacts:
            self.console.info(f"Relatório: {t.artifact_path('report')}")
        return t.status

    def _pause(self, reason: str) -> str:
        t = self.task
        # Um pedido de pausa já é atendido por esta pausa (não pode sobrar para a próxima retomada);
        # um pedido de cancelamento feito enquanto a tarefa esperava uma decisão vira cancelamento.
        if t.pop_control() == "cancel":
            t.status = "cancelled"
            t.log(t.current_step or "-", "cancelled", "cancelamento pedido pelo usuário")
            self.console.warn("Tarefa cancelada a pedido do usuário (branch/worktree preservadas).")
            return t.status
        t.status = "paused"
        t.pause_reason = reason
        t.save()
        self.console.warn(f"Tarefa pausada: {reason}")
        self.console.info(f"Para retomar: python main.py resume {t.id}")
        return t.status

    def _skip_reason(self, step: dict) -> str:
        """`skip_unless_file: <caminho>` (relativo à cópia de trabalho; aceita {{...}}): a etapa é pulada
        se o arquivo não existe ou está vazio. Ex.: uma etapa de agente que só tem trabalho quando uma
        etapa anterior deixou uma lista."""
        spec = step.get("skip_unless_file")
        if not spec or self.dry_run:
            return ""
        path = Path(render(str(spec), self.context(step)).strip())
        if not path.is_absolute():
            path = Path(self.workdir) / path
        try:
            if path.is_file() and path.read_text(encoding="utf-8", errors="replace").strip():
                return ""
        except OSError:
            pass
        return f"sem trabalho ({path.name} ausente ou vazio)"

    def _next_in_sequence(self, step_id: str) -> str | None:
        idx = next(i for i, s in enumerate(self.steps) if s["id"] == step_id)
        for s in self.steps[idx + 1 :]:
            if not s.get("only_on_failure"):
                return s["id"]
        return None

    # ============================================================ contexto
    def context(self, step: dict) -> dict:
        t, p = self.task, self.project
        limit = int(self.cfg["engine"].get("max_artifact_chars", 30000))
        artifacts = {name: truncate(t.read_artifact(name), limit) for name in t.artifacts}
        git = {"branch": t.branch or "", "base": t.base_branch or "", "base_commit": t.base_commit or "",
               "diff": "", "diff_stat": ""}
        if self.git_enabled and t.branch:
            git["diff"] = gitutils.diff(self.task_repo, t.base_commit, int(self.cfg["engine"].get("max_diff_chars", 40000)))
            git["diff_stat"] = gitutils.diff_stat(self.task_repo, t.base_commit)
        return {
            "task": {"id": t.id, "request": t.request, "dir": str(t.dir), "params": t.params, "batch": t.batch},
            "workdir": str(self.workdir),
            "validation": t.validation,
            "project": {
                "name": p.name,
                "repo": str(p.repo or ""),
                "test_command": p.test_command,
                "base_branch": p.base_branch,
                "protected_paths": ", ".join(p.protected_paths),
                "vars": p.vars,
            },
            "artifacts": artifacts,
            "paths": {name: str(t.dir / f) for name, f in t.artifacts.items()},
            "feedback": t.feedback.get(step["id"], ""),
            "human_requests": t.feedback.get("human_requests", ""),
            "last_failure": t.last_failure,
            "git": git,
        }

    def agent(self, role: str):
        if role not in self._agents:
            agent = create_agent(role, self.cfg, self.console, self.dry_run)
            if role == "reviewer" and self.cfg["safety"].get("require_distinct_reviewer"):
                dev = self.agent("developer").backend.name
                if dev == agent.backend.name and dev not in ("manual", "mock"):
                    raise BackendError(f"revisor e executor resolveram para o mesmo backend ('{dev}')")
                # Workflows de análise: o revisor também não pode ser o mesmo backend do analista.
                if any(s.get("role") == "analyst" for s in self.steps):
                    ana = self.agent("analyst").backend.name
                    if ana == agent.backend.name and ana not in ("manual", "mock"):
                        raise BackendError(f"revisor e analista resolveram para o mesmo backend ('{ana}')")
            self._agents[role] = agent
        return self._agents[role]

    # ============================================================ handlers
    def _step_agent(self, step: dict) -> StepResult:
        t = self.task
        role = step["role"]
        agent = self.agent(role)
        mode = step.get("mode") or agent.default_mode

        if mode == "write" and self.git_enabled and not t.worktree:
            if not t.branch:
                return StepResult("pause", "executor precisa de uma branch própria: adicione uma etapa git_branch antes")
            if gitutils.current_branch(self.project.repo) != t.branch:
                self.console.info(f"trocando para a branch {t.branch}")
                gitutils.checkout(self.project.repo, t.branch)

        output = step.get("output", f"{step['id']}.md")
        name = Path(output).stem
        pending = t.feedback.get(PENDING_AFTER_WRITE) == step["id"] and (t.dir / output).exists()
        if pending:
            # Retomada de uma pausa nas barreiras pós-escrita (ex.: autorizar exclusões): o executor
            # já trabalhou e as alterações estão no repositório. Não roda o agente de novo.
            self.console.info("retomando a autorização pendente, sem rodar o executor de novo")
            text = (t.dir / output).read_text(encoding="utf-8", errors="replace")
        else:
            prompt = render(step.get("prompt", "{{task.request}}"), self.context(step))
            # timeout da etapa (segundos) substitui o do backend: etapas longas (ex.: build inteiro) pedem mais.
            step_timeout = int(step["timeout"]) if step.get("timeout") else None
            text = agent.run(prompt, cwd=self.workdir, task_dir=t.dir, step_id=step["id"], mode=mode, project=self.project,
                             timeout=step_timeout)
            t.write_artifact(name, output, text)
            limit = int(self.cfg["engine"].get("max_artifact_chars", 30000))
            if len(text) > limit:
                self.console.warn(
                    f"{output} tem {len(text)} caracteres (limite {limit}): as próximas etapas recebem o texto cortado"
                )
        # O feedback humano NÃO é descartado aqui: ele se acumula a cada rejeição e
        # continua valendo nas próximas rodadas desta etapa.
        if step.get("append_to_failure"):
            t.last_failure = (t.last_failure + f"\n\n## Análise do agente auxiliar ({step['id']})\n\n{text}").strip()

        if mode == "write":
            blocked = self._after_write(step, text)
            if blocked:
                if blocked.status == "pause":
                    t.feedback[PENDING_AFTER_WRITE] = step["id"]
                    t.save()
                return blocked
            t.feedback.pop(PENDING_AFTER_WRITE, None)
            t.last_failure = ""  # o executor já consumiu o feedback da falha anterior

        if step.get("verdict"):
            verdict = parse_verdict(text)
            if verdict is None:
                d = self.console.ask_approval(
                    f"O revisor não emitiu um veredito reconhecível. Veja {t.dir / output}.\nConsiderar APROVADO?",
                    critical=True,
                    files=[t.dir / output],
                )
                if d.action == "pause":
                    return StepResult("pause", "veredito ausente; aguardando decisão humana")
                verdict = d.action == "approve"
            if not verdict:
                t.last_failure = f"A revisão ({step['id']}) pediu alterações:\n\n{text}"
                # Depois de N reprovações seguidas, quem decide se volta ao executor é o humano
                # (evita ciclos longos atrás de detalhes cada vez menores).
                rounds_before_human = int(step.get("rounds_before_human",
                                                   self.cfg["engine"].get("review_rounds_before_human", 2)))
                failed_reviews = int(t.visits.get(step["id"], 0)) + 1  # incluindo esta
                if rounds_before_human > 0 and failed_reviews >= rounds_before_human:
                    d = self.console.ask_approval(
                        f"O revisor reprovou {failed_reviews} vez(es) seguidas. Veja a revisão em {output}.\n"
                        "Seguir para a incorporação mesmo assim (você revisa o diff lá), ou voltar ao "
                        "executor com esta revisão (e um comentário seu, opcional)?",
                        critical=True,
                        files=[t.dir / output],
                        labels={"approve": "Seguir para a incorporação", "reject": "Voltar ao executor…"},
                    )
                    if d.action == "pause":
                        return StepResult("pause", "revisão reprovada; aguardando sua decisão")
                    if d.action == "approve":
                        t.last_failure = ""
                        return StepResult("ok", "revisor reprovou; o desenvolvedor decidiu seguir para a incorporação")
                    if (d.feedback or "").strip():
                        self._record_human_request(d.feedback)
                        t.last_failure += f"\n\nComentário do desenvolvedor:\n{d.feedback.strip()}"
                    # Rodada pedida pelo humano: zera o limite anti-ciclo do executor até a revisão.
                    target = step.get("on_fail")
                    if target:
                        self._reset_visits(target, step["id"])
                return StepResult("fail", "revisor pediu alterações")
            t.last_failure = ""
            return StepResult("ok", "revisor aprovou")
        return StepResult("ok", f"{name} salvo em {output}")

    def _reset_visits(self, first_step: str, last_step: str) -> None:
        """Zera o contador de rodadas das etapas de first_step até last_step (inclusive).
        O run() soma +1 à etapa atual ao terminar, então ela fica com 1 rodada."""
        ids = [s["id"] for s in self.steps]
        if first_step not in ids or last_step not in ids:
            return
        a, b = sorted((ids.index(first_step), ids.index(last_step)))
        for sid in ids[a:b + 1]:
            self.task.visits[sid] = 0
        self.task.save()

    def _record_human_request(self, text: str) -> None:
        """Acumula os pedidos de ajuste do desenvolvedor feitos durante a tarefa.
        Executor e revisor recebem todos eles ({{human_requests}})."""
        t = self.task
        if not (text or "").strip():
            return
        existing = t.feedback.get("human_requests", "")
        n = existing.count("### Pedido ") + 1
        t.feedback["human_requests"] = f"{existing}\n\n### Pedido {n}\n{text.strip()}".strip()
        t.save()

    def _after_write(self, step: dict, text: str) -> StepResult | None:
        """Barreiras de segurança após o executor alterar arquivos."""
        t, p = self.task, self.project
        if not self.git_enabled:
            return None
        changes = gitutils.status(self.task_repo)
        if not changes:
            self.console.warn("o executor não alterou nenhum arquivo")
        corrupted = find_mojibake(self.task_repo, [path for code, path in changes if "D" not in code])
        if corrupted:
            # Acentos corrompidos (PowerShell 5.1 do Windows): volta direto ao executor, sem gastar a revisão.
            t.last_failure = (
                "Há texto com ACENTUAÇÃO CORROMPIDA nos arquivos alterados (ex.: 'Ã£' no lugar de 'ã', '?' ou '�' "
                "no lugar de letras acentuadas). Corrija TODAS as ocorrências abaixo, restaurando o texto em "
                "português correto, em UTF-8.\n"
                "Causa: o Windows PowerShell 5.1 lê UTF-8 sem BOM como ANSI e pode estragar acentos ao gravar. "
                "Leia arquivos com `Get-Content -Encoding UTF8 -Raw` e EDITE SOMENTE com a ferramenta apply_patch "
                "(nunca com Set-Content/Out-File/Add-Content/redirecionamento ou textos colados em comandos do PowerShell).\n\n"
                + "\n".join(f"  - {x}" for x in corrupted)
            )
            self.console.warn(f"acentuação corrompida em {len(corrupted)} trecho(s); devolvendo ao executor")
            return StepResult("fail", "acentuação corrompida nos arquivos", jump=step["id"])
        reasons = []
        deleted = [path for code, path in changes if "D" in code]
        allowed = [x for x in deleted if any(fnmatch.fnmatch(x, pat) for pat in p.auto_approve_deletions)]
        if allowed:
            self.console.info(f"{len(allowed)} exclusão(ões) autorizada(s) por auto_approve_deletions")
        deleted = [x for x in deleted if x not in allowed]
        if deleted:
            reasons.append("Arquivos APAGADOS:\n" + "\n".join(f"  - {x}" for x in deleted))
        protected = [path for _, path in changes if any(fnmatch.fnmatch(path, pat) for pat in p.protected_paths)]
        if protected:
            reasons.append("Alterações em CAMINHOS PROTEGIDOS:\n" + "\n".join(f"  - {x}" for x in protected))
        if architecture_changed(text):
            reasons.append("O executor declarou ARQUITETURA_ALTERADA: SIM (veja 'Decisões pendentes').")

        if reasons:
            d = self.console.ask_approval(
                "\n\n".join(reasons) + f"\n\nAs alterações estão sem commit na branch {t.branch}.\n"
                "Autorizar, ou pedir ajustes ao executor (ele parte do código desta rodada)?",
                critical=True,
                files=[t.artifact_path(Path(step.get("output", f"{step['id']}.md")).stem)],
                labels={"approve": "Autorizar", "reject": "Pedir ajustes…"},
            )
            if d.action == "pause":
                return StepResult("pause", "alteração sensível aguardando autorização humana")
            if d.action == "reject":
                # Não desfaz nada: o executor roda de novo sobre o código atual, com o pedido.
                self._record_human_request(d.feedback)
                t.last_failure = (
                    "O desenvolvedor NÃO autorizou as alterações como estão e pediu ajustes. As alterações da "
                    "rodada anterior continuam no repositório, sem commit: parta delas e ajuste conforme o pedido "
                    f"(não desfaça o que não foi pedido).\n\nPedido do desenvolvedor:\n{d.feedback or '(sem comentário)'}"
                )
                self._reset_visits(step["id"], step["id"])
                return StepResult("fail", "ajustes pedidos pelo desenvolvedor", jump=step["id"])
        if p.auto_commit:
            # Numeração pelos commits já existentes na branch (não pelas rodadas, que podem ser zeradas).
            n = gitutils.commit_count(self.task_repo, t.base_commit) + 1
            # Mensagem neutra: descreve a tarefa, sem marcas de ferramenta/IA.
            title = t.request.strip().splitlines()[0].strip().rstrip(".")
            title = title if len(title) <= 72 else title[:69].rstrip() + "..."
            message = title if n == 1 else f"{title} (ajustes {n - 1})"
            if gitutils.commit_all(self.task_repo, message):
                self.console.success(f"commit na branch {t.branch}")
        return None

    def _step_approval(self, step: dict) -> StepResult:
        t = self.task
        message = render(step.get("message", "Aprovar esta etapa?"), self.context(step))
        files = [t.dir / t.artifacts[a] for a in step.get("show", []) if a in t.artifacts]
        d = self.console.ask_approval(message, critical=bool(step.get("critical")), files=files)
        if d.action == "approve":
            return StepResult("ok", "aprovado")
        if d.action == "pause":
            return StepResult("pause", d.feedback or "aguardando aprovação")
        target = step.get("on_reject")
        if not target:
            return StepResult("abort", f"rejeitado: {d.feedback}")
        # Acumula: cada rejeição soma às anteriores, para o agente não perder correções já pedidas.
        rounds = t.feedback.get(target, "")
        n = rounds.count("### Rejeição ") + 1
        entry = f"### Rejeição {n}\n{d.feedback or '(sem comentário)'}"
        t.feedback[target] = f"{rounds}\n\n{entry}".strip()
        return StepResult("fail", f"rejeitado: {d.feedback[:120]}", jump=target)

    def _step_command(self, step: dict) -> StepResult:
        t, p = self.task, self.project
        output = step.get("output", f"{step['id']}.md")
        name = Path(output).stem
        cmd = render(step.get("command", ""), self.context(step)).strip()

        if self.dry_run:
            t.write_artifact(name, output, f"# Testes\n\n[dry-run] comando não executado: `{cmd or '(test_command vazio)'}`\n")
            return StepResult("ok", "dry-run: comando não executado")

        if not cmd:
            if not step.get("required", True):
                return StepResult("ok", "sem comando configurado; etapa ignorada")
            d = self.console.ask_approval(
                f"O projeto não tem 'test_command' configurado ({p.dir / 'project.yaml'}).\n"
                "Toda implementação deve ter testes. Continuar SEM executar testes?",
                critical=True,
            )
            if d.action != "approve":
                return StepResult("pause", "configure test_command no project.yaml e retome")
            t.write_artifact(name, output, "# Testes\n\nNenhum comando de teste configurado (autorizado pelo humano).\n")
            return StepResult("ok", "seguindo sem testes (autorizado)")

        self.console.info(f"$ {cmd}")
        timeout = int(step.get("timeout", self.cfg["engine"].get("command_timeout", 1800)))
        try:
            env = dict(os.environ, PYTHONIOENCODING="utf-8")  # saída de scripts Python em UTF-8 no pipe
            # Pasta da tarefa: comandos longos podem olhar o pedido de pausa/cancelamento (.control) e parar no meio.
            env["ORQ_TASK_DIR"] = str(t.dir)
            if self.project.has_repo:
                # Numa cópia de trabalho (worktree) não há pastas geradas pela engine (ex.: Library da Unity):
                # os comandos de teste podem usar o repositório principal para encontrá-las.
                env["ORQ_MAIN_REPO"] = str(self.project.repo)
            proc = subprocess.run(
                cmd, shell=True, cwd=str(self.workdir), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout, env=env,
            )
            rc, out = proc.returncode, (proc.stdout or "") + (proc.stderr or "")
        except subprocess.TimeoutExpired as exc:
            rc, out = -1, f"TIMEOUT após {timeout}s\n{exc.stdout or ''}"
        for line in out.splitlines()[-15:]:
            self.console.stream(line)

        status = "PASSOU" if rc == 0 else "FALHOU"
        t.write_artifact(name, output, f"# Testes — {status}\n\nComando: `{cmd}`\nCódigo de saída: {rc}\n\n```\n{truncate(out, 20000)}\n```\n")
        if rc == 0:
            return StepResult("ok", "comando passou")
        t.last_failure = f"O comando `{cmd}` falhou (código {rc}). Final da saída:\n\n```\n{truncate(out, 8000)}\n```"
        return StepResult("fail", f"comando falhou (código {rc})")

    def _step_git_branch(self, step: dict) -> StepResult:
        t, p = self.task, self.project
        branch = t.branch or f"{p.branch_prefix}{t.id}"
        if self.dry_run:
            t.branch = branch
            return StepResult("ok", f"dry-run: branch {branch} não criada")
        if not gitutils.is_repo(p.repo):
            return StepResult("pause", f"{p.repo} não é um repositório git (rode 'git init' e faça um commit inicial)")
        repo = p.repo
        if p.worktrees_dir:
            return self._create_worktree(branch)
        if gitutils.current_branch(repo) == branch:
            return StepResult("ok", f"já na branch {branch}")
        if gitutils.branch_exists(repo, branch):
            t.base_branch = t.base_branch or gitutils.current_branch(repo)
            gitutils.checkout(repo, branch)
            t.branch = branch
            return StepResult("ok", f"branch {branch} retomada")
        if gitutils.is_dirty(repo):
            d = self.console.ask_approval(
                f"O repositório {repo} tem alterações não commitadas.\n"
                "Elas serão levadas para a branch da IA e misturadas ao trabalho dela. Continuar mesmo assim?",
                critical=True,
            )
            if d.action != "approve":
                return StepResult("pause", "commite ou guarde (git stash) suas alterações e retome")
        t.base_branch = gitutils.current_branch(repo)
        t.base_commit = gitutils.head(repo)
        gitutils.create_branch(repo, branch)
        t.branch = branch
        t.save()
        return StepResult("ok", f"branch {branch} criada a partir de {t.base_branch}")

    def _create_worktree(self, branch: str) -> StepResult:
        """Cria (ou retoma) a cópia de trabalho própria da tarefa. O repositório principal não muda de
        branch e alterações não commitadas nele não são levadas para a tarefa."""
        t, p = self.task, self.project
        path = Path(p.worktrees_dir) / t.id
        if t.worktree and Path(t.worktree).exists():
            if not t.base_branch or not t.base_commit:
                t.base_branch = t.base_branch or gitutils.current_branch(p.repo)
                if not t.base_commit and t.branch:
                    mb = gitutils._git(p.repo, "merge-base", t.base_branch, t.branch, check=False)
                    t.base_commit = (mb.stdout or "").strip() or None
                t.save()
            return StepResult("ok", f"cópia de trabalho retomada em {t.worktree}")
        path.parent.mkdir(parents=True, exist_ok=True)
        with concurrency.repo_lock(p.repo):  # tarefas paralelas não criam worktrees ao mesmo tempo
            if gitutils.branch_exists(p.repo, branch):
                # branch que sobrou de uma execução interrompida: a base pode não ter sido gravada
                t.base_branch = t.base_branch or gitutils.current_branch(p.repo)
                if not t.base_commit:
                    mb = gitutils._git(p.repo, "merge-base", t.base_branch, branch, check=False)
                    t.base_commit = (mb.stdout or "").strip() or None
                gitutils._git(p.repo, "worktree", "add", str(path), branch)
            else:
                t.base_branch = gitutils.current_branch(p.repo)
                t.base_commit = gitutils.head(p.repo)
                if not t.base_commit:
                    return StepResult("pause", f"{p.repo} não tem nenhum commit: faça um commit inicial para usar worktrees")
                gitutils.worktree_add(p.repo, path, branch, t.base_commit)
        t.branch = branch
        t.worktree = str(path)
        t.save()
        return StepResult("ok", f"branch {branch} criada em uma cópia de trabalho própria: {path}")

    def _remove_worktree(self) -> bool:
        """Remove a cópia de trabalho da tarefa. Se não der (arquivo travado), avisa e mantém o
        caminho em task.worktree para o 'main.py limpar' tentar de novo depois."""
        t = self.task
        if not t.worktree:
            return True
        ok, err = gitutils.worktree_remove(self.project.repo, Path(t.worktree))
        if not ok:
            self.console.warn(f"não consegui remover a cópia de trabalho {t.worktree}: {err} "
                              "(rode 'python main.py limpar' depois)")
            return False
        self.console.info(f"cópia de trabalho removida: {t.worktree}")
        t.worktree = ""
        t.save()
        return True

    def _delete_merged_branch(self, target: str) -> None:
        """Depois do merge, apaga a branch da tarefa (só se ela estiver integrada em `target`)."""
        t, p = self.task, self.project
        if not p.delete_merged_branches or not t.branch or t.branch == target:
            return
        if not gitutils.is_merged(p.repo, t.branch, target):
            return
        ok, err = gitutils.branch_delete(p.repo, t.branch)
        if ok:
            self.console.info(f"branch {t.branch} apagada (já incorporada em {target})")
        else:
            self.console.warn(f"branch {t.branch} mantida: {err}")

    def _step_report(self, step: dict) -> StepResult:
        t, p = self.task, self.project
        lines = [
            f"# Relatório — {t.id}", "",
            f"- **Projeto:** {p.name}",
            f"- **Workflow:** {t.workflow}",
            f"- **Branch:** {t.branch or '-'} (base: {t.base_branch or '-'})",
            f"- **Gerado em:** {t.updated_at}", "",
            "## Solicitação", "", t.request, "",
            "## Linha do tempo", "",
            "| Horário | Etapa | Evento | Detalhe |", "|---|---|---|---|",
        ]
        for h in t.history:
            detail = (h.get("detail") or "").splitlines()[0][:100] if h.get("detail") else ""
            lines.append(f"| {h['ts'][11:]} | {h['step']} | {h['event']} | {detail.replace('|', '/')} |")
        lines += ["", "## Artefatos", ""]
        lines += [f"- [{f}]({f})" for name, f in t.artifacts.items() if name != "report"]
        if self.git_enabled and t.branch:
            stat = gitutils.diff_stat(self.task_repo, t.base_commit).strip()
            lines += ["", "## Alterações", "", "```", stat or "(nenhuma)", "```"]
        review = next((t.read_artifact(n) for n in ("review", "final_review") if n in t.artifacts), "")
        if review:
            verdict = parse_verdict(review)
            lines += ["", "## Revisão", "", "Veredito: " + {True: "APROVADO", False: "ALTERAÇÕES NECESSÁRIAS", None: "não informado"}[verdict]]
        lines += [
            "", "## Próximos passos", "",
            f"1. Revise o diff: `git diff {t.base_branch or p.base_branch}...{t.branch}`" if t.branch else "1. Revise os artefatos.",
            "2. Aprove a incorporação na etapa seguinte, ou faça o merge manualmente.",
        ]
        t.write_artifact("report", step.get("output", "report.md"), "\n".join(lines) + "\n")
        return StepResult("ok", f"relatório em {t.dir / step.get('output', 'report.md')}")

    def _commit_generated_files_or_report(self, when: str) -> StepResult | None:
        """Commita na branch da tarefa os arquivos gerados pela engine (ex.: .meta da Unity,
        criados com o editor aberto). Qualquer outra alteração pendente pausa a tarefa,
        listando os arquivos, para não misturar trabalho de fora no merge."""
        repo = self.task_repo
        changes = gitutils.status(repo)
        if not changes:
            return None
        generated = [path for _, path in changes if path.endswith(".meta")]
        others = [f"{code.strip() or '?'} {path}" for code, path in changes if not path.endswith(".meta")]
        if others:
            shown = "\n".join(f"  - {x}" for x in others[:15]) + ("\n  - ..." if len(others) > 15 else "")
            return StepResult(
                "pause",
                f"há alterações sem commit no repositório ({when}):\n{shown}\n"
                "Commite, descarte ou guarde com 'git stash' e retome.",
            )
        if gitutils.commit_all(repo, "Adiciona arquivos .meta gerados pela Unity"):
            self.console.success(f"{len(generated)} arquivo(s) .meta gerados pela Unity commitados na branch {self.task.branch}")
        return None

    def _step_merge(self, step: dict) -> StepResult:
        t, p = self.task, self.project
        if not self.git_enabled or not t.branch:
            return StepResult("ok", "sem git: nada para incorporar")
        if step.get("require_validation") and (t.validation or {}).get("status") != "passed":
            # Usado nos workflows de recompilação: sem validação determinística aprovada não há merge,
            # mesmo que a IA tenha aprovado.
            return StepResult("pause", "merge bloqueado: a validação determinística não passou "
                                       f"(status: {(t.validation or {}).get('status', 'não executada')})")
        target = t.base_branch or p.base_branch
        report = t.artifact_path("report")
        revise_to = step.get("on_revise", "implement")
        can_revise = revise_to in self.by_id
        d = self.console.ask_approval(
            f"Incorporar a branch {t.branch} em {target}? (git merge --no-ff, sem push)\n"
            + ("Pedir ajustes volta ao executor com o seu pedido; depois passa de novo por testes e revisão "
               "e retorna a esta etapa.\n" if can_revise else "")
            + "Encerrar sem incorporar mantém a branch para revisão manual e conclui a tarefa.",
            critical=True,
            files=[report] if report else [],
            allow_close=True,
            labels={"approve": "Incorporar", "reject": "Pedir ajustes…", "close": "Encerrar sem incorporar"},
        )
        if d.action == "pause":
            return StepResult("pause", "aguardando decisão sobre a incorporação")
        if d.action == "close" or (d.action == "reject" and not can_revise):
            self._remove_worktree()
            return StepResult("ok", f"branch {t.branch} preservada, sem merge")
        if d.action == "reject":
            self._record_human_request(d.feedback)
            t.last_failure = (
                "Na etapa de incorporação, o desenvolvedor revisou o resultado e pediu ajustes antes do merge.\n\n"
                f"Pedido do desenvolvedor:\n{d.feedback or '(sem comentário)'}"
            )
            # Rodada pedida por um humano não consome o limite anti-ciclo dos agentes.
            self._reset_visits(revise_to, step["id"])
            return StepResult("fail", "ajustes pedidos na incorporação", jump=revise_to)
        with concurrency.repo_lock(p.repo):  # um merge por vez no repositório principal
            return self._merge_locked(t, p, target, step)

    def _merge_locked(self, t, p, target: str, step: dict | None = None) -> StepResult:
        blocked = self._commit_generated_files_or_report(f"antes de incorporar {t.branch}")
        if blocked:
            return blocked
        refresh_to = (step or {}).get("require_up_to_date")
        if refresh_to and refresh_to in self.by_id and not gitutils.is_ancestor(p.repo, target, t.branch):
            # Tarefas paralelas: outra tarefa foi incorporada depois que esta integrou a base. O que foi
            # validado não é o que o merge produziria; volta para integrar de novo e revalidar.
            return StepResult("fail", f"{target} mudou desde a última integração desta branch; "
                                      f"voltando para '{refresh_to}'", jump=refresh_to)
        if t.worktree:
            # A tarefa trabalhou numa cópia própria: o repositório principal continua na branch base
            # (ex.: com a Unity aberta) e recebe o merge ali mesmo, sem trocar de branch.
            current = gitutils.current_branch(p.repo)
            if current != target:
                return StepResult("pause", f"o repositório principal está na branch {current}, não em {target}: "
                                           f"volte para {target} e retome")
        else:
            gitutils.checkout(p.repo, target)
        ok, out = gitutils.merge(p.repo, t.branch, f"Merge {t.branch}: {t.request.splitlines()[0][:60]}")
        if not ok:
            gitutils.merge_abort(p.repo)
            if not t.worktree:
                gitutils.checkout(p.repo, t.branch)
            return StepResult("pause", f"merge com conflito, abortado. Resolva manualmente. {out[-500:]}")
        t.merged = True
        if self._remove_worktree():  # a branch não pode ser apagada enquanto uma worktree a usa
            self._delete_merged_branch(target)
        return StepResult("ok", f"{t.branch} incorporada em {target}")
