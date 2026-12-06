"""Etapas da análise de funções (workflows ps2_function_*). Extensão aditiva do motor.

Tipos de etapa novos (registrados no Engine, sem alterar os existentes):
    extract_json     extrai e valida o bloco ```json da resposta do analista
    verify           roda os verificadores DETERMINÍSTICOS do projeto (montar, linkar, comparar bytes)
    analysis_report  relatório que separa a análise de IA da validação determinística

Workflows com "access: read_only" têm as etapas de agente forçadas a read_only e cercadas por uma
foto do repositório (git status + arquivos de read_only_paths) antes e depois: qualquer alteração
pausa a tarefa como violação. A conclusão de uma IA nunca vira prova de correspondência binária:
só o resultado de "verify" preenche task.validation.
"""

from __future__ import annotations

import glob
import json
import os
import re
import struct
import subprocess
import time
from pathlib import Path

from . import gitutils
from .templating import render, truncate
from .workflow import StepResult

SCHEMA_ID = "ps2_function_analysis/1"
CONFIDENCE = {"baixa": "baixa", "low": "baixa", "media": "media", "média": "media", "medium": "media",
              "alta": "alta", "high": "alta"}
_JSON_BLOCK = re.compile(r"```json\s*\n(.*?)\n\s*```", re.S | re.I)


# =============================================================== somente leitura
def _status_no_locks(repo: Path) -> list[tuple[str, str]]:
    """git status sem gravar no índice (--no-optional-locks): a conferência não altera o repositório
    nem disputa o index.lock com outras tarefas ou com o seu próprio git."""
    out = gitutils._git(repo, "--no-optional-locks", "status", "--porcelain", "-uall").stdout
    result = []
    for line in out.splitlines():
        if len(line) >= 4:
            path = line[3:].split(" -> ", 1)[-1]
            result.append((line[:2], path.strip('"')))
    return result


def repo_snapshot(repo: Path | None, read_only_paths: list | None = None, file_cap: int = 200_000) -> dict:
    """Foto barata do estado do repositório para detectar alterações feitas por um agente.

    Com git: HEAD + (código, tamanho, mtime) de cada arquivo listado no git status (inclui não
    rastreados). Sem git: tamanho/mtime de todos os arquivos (até file_cap). Mais os arquivos de
    read_only_paths, que podem estar ignorados pelo git (ex.: ELF de referência em local-data/).
    """
    snap: dict = {}
    if repo and Path(repo).is_dir():
        repo = Path(repo)
        if gitutils.is_repo(repo):
            snap["HEAD"] = gitutils.head(repo) or ""
            for code, path in _status_no_locks(repo):
                f = repo / path
                try:
                    st = f.stat()
                    snap[f"git:{path}"] = (code, st.st_size, st.st_mtime_ns)
                except OSError:
                    snap[f"git:{path}"] = (code, -1, -1)
        else:
            n = 0
            for dirpath, dirnames, filenames in os.walk(repo):
                dirnames[:] = [d for d in dirnames if d != ".git"]
                for fn in filenames:
                    f = Path(dirpath) / fn
                    try:
                        st = f.stat()
                    except OSError:
                        continue
                    snap[f"file:{f.relative_to(repo).as_posix()}"] = (st.st_size, st.st_mtime_ns)
                    n += 1
                    if n >= file_cap:
                        break
    for pattern in read_only_paths or []:
        base = Path(pattern)
        full = str(base if base.is_absolute() or not repo else Path(repo) / pattern)
        for f in glob.glob(full, recursive=True):
            try:
                st = Path(f).stat()
            except OSError:
                continue
            if Path(f).is_file():
                snap[f"ro:{Path(f).as_posix()}"] = (st.st_size, st.st_mtime_ns)
    return snap


def snapshot_changes(before: dict, after: dict) -> list[str]:
    keys = sorted(set(before) | set(after))
    changed = []
    for k in keys:
        if before.get(k) != after.get(k):
            if k == "HEAD":
                changed.append("HEAD (commit novo ou troca de branch)")
            else:
                changed.append(k.split(":", 1)[1])
    return changed


def guarded_read_only(engine, step: dict, handler) -> StepResult:
    """Executa uma etapa de workflow somente leitura e confere que o repositório não mudou."""
    t, p = engine.task, engine.project
    if step["type"] == "agent":
        step = {**step, "mode": "read_only"}  # nunca escreve, mesmo que o papel seja o executor
    repo = engine.task_repo if p.has_repo else None
    before = repo_snapshot(repo, p.read_only_paths) if not engine.dry_run else {}
    result = handler(step)
    if engine.dry_run:
        return result
    changed = snapshot_changes(before, repo_snapshot(repo, p.read_only_paths))
    if changed:
        shown = "\n".join(f"  - {x}" for x in changed[:20]) + ("\n  - ..." if len(changed) > 20 else "")
        t.params = {**t.params, "read_only_violation": changed[:200]}
        t.save()
        return StepResult(
            "pause",
            f"VIOLAÇÃO de somente leitura: a etapa '{step['id']}' alterou arquivos do projeto:\n{shown}\n"
            "Nada foi desfeito. Confira as alterações (git status/diff), desfaça o que não for seu e retome.",
        )
    return result


# ================================================================ JSON estruturado
def extract_json_block(text: str):
    blocks = _JSON_BLOCK.findall(text or "")
    candidates = [blocks[-1]] if blocks else [text or ""]
    last_error = "nenhum bloco ```json encontrado na resposta"
    for raw in candidates:
        try:
            return json.loads(raw), ""
        except ValueError as exc:
            last_error = f"JSON inválido: {exc}" if blocks else last_error
    return None, last_error


def validate_function_analysis(data, mode: str = "read_only") -> tuple[dict | None, list[str], list[str]]:
    """-> (dados normalizados, erros, avisos)."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(data, dict):
        return None, ["o JSON precisa ser um objeto"], warnings
    out = dict(data)
    out["schema"] = SCHEMA_ID
    if not isinstance(out.get("summary"), str) or not out["summary"].strip():
        errors.append("'summary' ausente ou vazio")
    for key in ("facts", "hypotheses", "questions"):
        if not isinstance(out.get(key, []), list):
            errors.append(f"'{key}' precisa ser uma lista")
            out[key] = []
        out.setdefault(key, [])
    for i, fact in enumerate(out["facts"], 1):
        if not isinstance(fact, dict) or not str(fact.get("statement", "")).strip():
            errors.append(f"facts[{i}]: precisa de 'statement'")
            continue
        ev = fact.get("evidence")
        if not isinstance(ev, list) or not [e for e in ev if str(e).strip()]:
            errors.append(f"facts[{i}]: fato sem evidência ('evidence' vazio). Sem evidência, é hipótese.")
    for i, hyp in enumerate(out["hypotheses"], 1):
        if not isinstance(hyp, dict) or not str(hyp.get("statement", "")).strip():
            errors.append(f"hypotheses[{i}]: precisa de 'statement'")
            continue
        conf = CONFIDENCE.get(str(hyp.get("confidence", "")).strip().lower())
        if not conf:
            errors.append(f"hypotheses[{i}]: 'confidence' deve ser baixa, media ou alta")
        else:
            hyp["confidence"] = conf
    conf = CONFIDENCE.get(str(out.get("confidence", "")).strip().lower())
    if not conf:
        errors.append("'confidence' (geral) deve ser baixa, media ou alta")
    else:
        out["confidence"] = conf
    proposals = out.get("proposals") or []
    if not isinstance(proposals, list):
        errors.append("'proposals' precisa ser uma lista")
        proposals = []
    if mode != "propose" and proposals:
        warnings.append(f"{len(proposals)} proposta(s) descartada(s): a tarefa está no modo somente leitura")
        proposals = []
    out["proposals"] = proposals
    out["mode"] = mode
    return (out if not errors else None), errors, warnings


SCHEMAS = {SCHEMA_ID: validate_function_analysis, "ps2_function_analysis": validate_function_analysis}


def step_extract_json(engine, step: dict) -> StepResult:
    t = engine.task
    source = step.get("source", "analysis")
    output = step.get("output", "analysis.json")
    text = t.read_artifact(source)
    if not text.strip():
        return StepResult("fail", f"artefato '{source}' vazio ou ausente")
    data, err = extract_json_block(text)
    mode = str(t.params.get("analysis_mode") or "read_only")
    validator = SCHEMAS.get(step.get("schema", SCHEMA_ID))
    if validator is None:
        return StepResult("pause", f"esquema desconhecido '{step.get('schema')}'")
    errors = [err] if data is None else []
    warnings: list[str] = []
    if data is not None:
        data, errors, warnings = validator(data, mode)
    for w in warnings:
        engine.console.warn(w)
    if errors:
        t.last_failure = (
            f"A resposta estruturada da etapa '{source}' é inválida. Refaça a análise COMPLETA e termine com um "
            "único bloco ```json válido no formato pedido. Problemas:\n" + "\n".join(f"- {e}" for e in errors)
        )
        return StepResult("fail", "análise estruturada inválida: " + "; ".join(errors)[:200])
    if warnings:
        data["warnings"] = warnings
    t.write_artifact(step.get("name", "analysis_data"), output, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    t.last_failure = ""
    return StepResult("ok", f"análise estruturada válida em {output} ({len(data['facts'])} fato(s), "
                            f"{len(data['hypotheses'])} hipótese(s))")


# ================================================================ comparação de bytes
class CompareError(ValueError):
    def __init__(self, message: str, missing: bool = False):
        super().__init__(message)
        self.missing = missing  # arquivo candidato ausente ou faixa não coberta (função ainda não reconstruída)


def parse_int(value) -> int:
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    if ":" in text:  # "ram:0010abcd": endereço do Ghidra, sempre hexadecimal
        return int(text.split(":", 1)[1].removeprefix("0x"), 16)
    return int(text, 16) if text.startswith("0x") else int(text, 10)


def elf_segments(data: bytes) -> list[tuple[int, int, int]]:
    """[(vaddr, offset, filesz)] dos segmentos PT_LOAD de um ELF32 little-endian."""
    if data[:4] != b"\x7fELF":
        raise CompareError("não é um ELF (magic ausente)")
    if data[4] != 1 or data[5] != 1:
        raise CompareError("só ELF32 little-endian é suportado")
    phoff, = struct.unpack_from("<I", data, 0x1C)
    phentsize, phnum = struct.unpack_from("<HH", data, 0x2A)
    segs = []
    for i in range(phnum):
        p_type, p_offset, p_vaddr, _p_paddr, p_filesz = struct.unpack_from("<IIIII", data, phoff + i * phentsize)
        if p_type == 1 and p_filesz:
            segs.append((p_vaddr, p_offset, p_filesz))
    if not segs:
        raise CompareError("ELF sem segmentos PT_LOAD")
    return segs


class Image:
    """Arquivo binário endereçável por endereço virtual (ELF via PT_LOAD, ou binário cru com base)."""

    def __init__(self, path: Path, fmt: str = "auto", base: int | None = None, label: str = ""):
        self.path = Path(path)
        self.label = label or self.path.name
        if not self.path.is_file():
            raise CompareError(f"{label or 'arquivo'} não existe: {self.path}", missing=label == "candidato")
        self.data = self.path.read_bytes()
        is_elf = self.data[:4] == b"\x7fELF"
        self.fmt = ("elf" if is_elf else "raw") if fmt == "auto" else fmt
        if self.fmt == "elf":
            self.segs = elf_segments(self.data)
        else:
            if base is None:
                raise CompareError(f"{self.label}: binário cru precisa de '*_base' (endereço do primeiro byte)")
            self.segs = [(base, 0, len(self.data))]

    def read(self, start: int, end: int) -> bytes:
        for vaddr, offset, size in self.segs:
            if vaddr <= start and end <= vaddr + size:
                return self.data[offset + (start - vaddr): offset + (end - vaddr)]
        raise CompareError(f"{self.label}: faixa 0x{start:08x}-0x{end:08x} fora dos segmentos carregados",
                           missing=self.label == "candidato")


def compare_ranges(reference: Image, candidate: Image, ranges: list[tuple[int, int]], max_listed: int = 20) -> dict:
    total = diff_bytes = 0
    words = []
    per_range = []
    for start, end in ranges:
        ref, cand = reference.read(start, end), candidate.read(start, end)
        n = sum(1 for a, b in zip(ref, cand) if a != b)
        total += end - start
        diff_bytes += n
        per_range.append({"start": f"0x{start:08x}", "end": f"0x{end:08x}", "bytes": end - start, "diff_bytes": n})
        for off in range(0, end - start, 4):
            a, b = ref[off:off + 4], cand[off:off + 4]
            if a != b and len(words) < max_listed:
                words.append({"addr": f"0x{start + off:08x}", "reference": a.hex(), "candidate": b.hex()})
    return {"total_bytes": total, "diff_bytes": diff_bytes, "match": diff_bytes == 0 and total > 0,
            "ranges": per_range, "first_diff_words": words}


def task_ranges(task) -> list[tuple[int, int]]:
    ranges = []
    for fn in task.params.get("functions") or []:
        for start, end in fn.get("ranges") or []:
            ranges.append((parse_int(start), parse_int(end)))
    return ranges


def builtin_compare_bytes(c: dict, ctx: dict, task) -> dict:
    def opt(key, default=None):
        value = c.get(key, default)
        return render(value, ctx).strip() if isinstance(value, str) else value

    ref_base, cand_base = opt("reference_base"), opt("candidate_base")
    reference = Image(Path(opt("reference", "")), opt("reference_format", "auto"),
                      parse_int(ref_base) if ref_base not in (None, "") else None, "referência")
    candidate = Image(Path(opt("candidate", "")), opt("candidate_format", "auto"),
                      parse_int(cand_base) if cand_base not in (None, "") else None, "candidato")
    raw_ranges = c.get("ranges", "functions")
    if raw_ranges == "functions":
        ranges = task_ranges(task)
        if not ranges:
            raise CompareError("a tarefa não tem faixas de função (params.functions) para comparar")
    elif raw_ranges == "all":
        ranges = [(v, v + s) for v, _o, s in candidate.segs]
    else:
        ranges = [(parse_int(render(str(a), ctx)), parse_int(render(str(b), ctx))) for a, b in raw_ranges]
    return compare_ranges(reference, candidate, ranges)


# ================================================================ verificação
def _verification_status(results: list[dict]) -> str:
    ran = [r for r in results if r["status"] in ("passed", "failed")]
    if any(r["status"] == "failed" and not r.get("optional") for r in results):
        return "failed"
    return "passed" if ran else "skipped"


def step_verify(engine, step: dict) -> StepResult:
    t, p = engine.task, engine.project
    vcfg = p.verification or {}
    commands = step["commands"] if "commands" in step else (vcfg.get("commands") or [])
    required = bool(step.get("required", vcfg.get("required", False)))
    read_only = engine.workflow.get("access") == "read_only"
    md_name, json_name = step.get("output", "verification.md"), step.get("data_output", "verification.json")
    results: list[dict] = []
    validation = {"status": "not_run", "ran_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "commands": results,
                  "byte_match": None, "source": "verificadores determinísticos do projeto"}

    def finish(status: str, message: str, result: str) -> StepResult:
        validation["status"] = status
        compares = [r for r in results if r.get("kind") == "compare" and r["status"] in ("passed", "failed")]
        if compares:
            validation["byte_match"] = all(r["status"] == "passed" for r in compares)
        t.validation = validation
        t.write_artifact(Path(json_name).stem, json_name, json.dumps(validation, ensure_ascii=False, indent=2) + "\n")
        t.write_artifact(Path(md_name).stem, md_name, render_verification_md(validation, message))
        return StepResult(result, message)

    if engine.dry_run:
        for c in commands:
            results.append({"name": c.get("name", "?"), "kind": c.get("kind", "other"), "status": "dry_run"})
        return finish("dry_run", "dry-run: verificadores não executados", "ok")
    if not commands:
        if required:
            return StepResult("pause", f"nenhum verificador configurado: preencha verification.commands em "
                                       f"{p.dir / 'project.yaml'} e retome")
        return finish("not_configured", "nenhum verificador configurado (correspondência binária NÃO verificada)", "ok")

    ctx = engine.context(step)
    logs = t.dir / "verification"
    logs.mkdir(exist_ok=True)
    workdir = engine.workdir
    for i, c in enumerate(commands, 1):
        name = re.sub(r"[^\w.-]+", "_", str(c.get("name") or f"comando{i}"))
        kind = str(c.get("kind", "other"))
        writes = str(c.get("writes", "none" if c.get("builtin") else "repo"))
        entry = {"name": name, "kind": kind, "optional": bool(c.get("optional"))}
        results.append(entry)
        if read_only and writes == "repo":
            entry.update(status="skipped", reason="escreve no repositório; roda só em workflow com worktree "
                                                  "(ex.: ps2_function_apply)")
            continue
        started = time.time()
        if c.get("builtin") == "compare_bytes":
            entry["command"] = "builtin:compare_bytes"
            try:
                cmp = builtin_compare_bytes(c, ctx, t)
            except CompareError as exc:
                if exc.missing and str(c.get("missing", "fail")) == "skip":
                    entry.update(status="skipped", reason=f"nada a comparar ainda: {exc}")
                else:
                    entry.update(status="failed", error=str(exc))
            except (ValueError, OSError, struct.error) as exc:
                entry.update(status="failed", error=str(exc))
            else:
                entry.update(status="passed" if cmp["match"] else "failed", compare=cmp)
                if not cmp["match"]:
                    entry["error"] = f"{cmp['diff_bytes']} de {cmp['total_bytes']} byte(s) diferentes"
        elif c.get("builtin"):
            entry.update(status="failed", error=f"verificador embutido desconhecido '{c['builtin']}'")
        elif c.get("command"):
            cmd = render(str(c["command"]), ctx).strip()
            entry["command"] = cmd
            cwd = t.dir if str(c.get("cwd", "task" if read_only and writes == "task" else "workdir")) == "task" else workdir
            # PYTHONIOENCODING: scripts Python filhos escrevem UTF-8 no pipe (no Windows o padrão é cp1252).
            env = dict(os.environ, ORQ_TASK_DIR=str(t.dir), PYTHONIOENCODING="utf-8",
                       ORQ_FUNCTION_RANGES=",".join(f"0x{a:08x}-0x{b:08x}" for a, b in task_ranges(t)))
            if p.has_repo:
                env["ORQ_MAIN_REPO"] = str(p.repo)
            timeout = int(c.get("timeout", engine.cfg["engine"].get("command_timeout", 1800)))
            engine.console.info(f"[verificador {name}] $ {cmd}")
            try:
                proc = subprocess.run(cmd, shell=True, cwd=str(cwd), capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=timeout, env=env)
                rc, out = proc.returncode, (proc.stdout or "") + (proc.stderr or "")
            except subprocess.TimeoutExpired as exc:
                rc, out = -1, f"TIMEOUT após {timeout}s\n{exc.stdout or ''}"
            (logs / f"{name}.log").write_text(out, encoding="utf-8")
            entry.update(status="passed" if rc == 0 else "failed", returncode=rc, log=f"verification/{name}.log",
                         tail=truncate(out, 3000))
            if rc != 0:
                entry["error"] = f"código de saída {rc}"
        else:
            entry.update(status="failed", error="comando sem 'command' nem 'builtin'")
        entry["seconds"] = round(time.time() - started, 2)
        if entry["status"] == "failed" and not entry["optional"] and c.get("stop_on_fail", True):
            break

    status = _verification_status(results)
    if status == "failed":
        failed = [r for r in results if r["status"] == "failed" and not r.get("optional")]
        t.last_failure = (
            "VALIDAÇÃO DETERMINÍSTICA FALHOU (montagem, link ou comparação de bytes). Isto prevalece sobre "
            "qualquer conclusão de IA.\n\n" + "\n".join(
                f"- {r['name']} ({r['kind']}): {r.get('error', '')}\n{_diff_lines(r)}{r.get('tail', '')[-2000:]}"
                for r in failed)
        )
        return finish("failed", f"validação falhou em {', '.join(r['name'] for r in failed)}", "fail")
    if status == "skipped":
        return finish("skipped", "verificadores ignorados neste workflow (correspondência binária NÃO verificada)", "ok")
    return finish("passed", "verificadores determinísticos passaram", "ok")


def _diff_lines(r: dict) -> str:
    words = (r.get("compare") or {}).get("first_diff_words") or []
    if not words:
        return ""
    return "  Palavras diferentes (endereço: referência != candidato):\n" + "".join(
        f"  {w['addr']}: {w['reference']} != {w['candidate']}\n" for w in words)


STATUS_PT = {"passed": "PASSOU", "failed": "FALHOU", "skipped": "IGNORADO", "not_configured": "NÃO CONFIGURADO",
             "not_run": "NÃO EXECUTADO", "dry_run": "DRY-RUN (não executado)"}


def render_verification_md(v: dict, message: str) -> str:
    lines = [f"# Validação determinística — {STATUS_PT.get(v['status'], v['status'])}", "",
             "Resultado das ferramentas do projeto (montar, linkar, comparar bytes). É independente da análise "
             "de IA e é o único que decide correspondência binária.", "", f"_{message}_", ""]
    bm = v.get("byte_match")
    lines.append("Correspondência de bytes: " + {True: "**IDÊNTICO**", False: "**DIVERGENTE**",
                                                  None: "não verificada"}[bm])
    lines += ["", "| Verificador | Tipo | Resultado | Detalhe |", "|---|---|---|---|"]
    for r in v["commands"]:
        detail = r.get("error") or r.get("reason") or r.get("command") or ""
        lines.append(f"| {r['name']} | {r['kind']} | {STATUS_PT.get(r['status'], r['status'])} | "
                     f"{str(detail).replace('|', '/')[:160]} |")
    for r in v["commands"]:
        if r.get("compare"):
            c = r["compare"]
            lines += ["", f"## {r['name']}: {c['diff_bytes']} de {c['total_bytes']} byte(s) diferentes", ""]
            lines += [f"- {x['start']}–{x['end']}: {x['diff_bytes']}/{x['bytes']}" for x in c["ranges"]]
            if c["first_diff_words"]:
                lines += ["", "```", *[f"{w['addr']}: ref {w['reference']}  cand {w['candidate']}"
                                       for w in c["first_diff_words"]], "```"]
        elif r.get("tail") and r["status"] == "failed":
            lines += ["", f"## Saída de {r['name']} (final)", "", "```", r["tail"][-3000:], "```"]
    return "\n".join(lines) + "\n"


# ================================================================ relatório
def step_analysis_report(engine, step: dict) -> StepResult:
    t, p = engine.task, engine.project
    try:
        analysis = json.loads(t.read_artifact(step.get("analysis", "analysis_data")) or "{}")
    except ValueError:
        analysis = {}
    from .workflow import parse_verdict
    review_text = t.read_artifact("review")
    verdict = parse_verdict(review_text) if review_text else None
    v = t.validation or {"status": "not_run", "byte_match": None, "commands": []}
    functions = t.params.get("functions") or []
    binary_match = v.get("status") == "passed" and v.get("byte_match") is True

    lines = [f"# Relatório de análise de função — {t.id}", "",
             f"- **Projeto:** {p.name}", f"- **Workflow:** {t.workflow}",
             f"- **Modo:** {t.params.get('analysis_mode', 'read_only')}",
             f"- **Lote:** {t.batch or '-'}", ""]
    if functions:
        lines += ["## Funções", "", "| Nome | Entrada | Faixas | Tamanho |", "|---|---|---|---|"]
        for fn in functions:
            ranges = ", ".join(f"{a}–{b}" for a, b in fn.get("ranges") or [])
            lines.append(f"| {fn.get('name', '?')} | {fn.get('entry', '?')} | {ranges} | {fn.get('size', '?')} |")
        lines.append("")
    lines += ["## 1. Análise de IA (documentação; NÃO é prova de correspondência)", ""]
    if analysis:
        lines += [f"- Resumo: {analysis.get('summary', '').strip()}",
                  f"- Confiança geral: {analysis.get('confidence', '?')}",
                  f"- Fatos com evidência: {len(analysis.get('facts', []))} · Hipóteses: "
                  f"{len(analysis.get('hypotheses', []))} · Dúvidas: {len(analysis.get('questions', []))}",
                  f"- Propostas (não aplicadas): {len(analysis.get('proposals', []))}"]
    else:
        lines.append("- Análise estruturada indisponível.")
    lines.append("- Revisão independente: " + {True: "APROVADO", False: "ALTERAÇÕES NECESSÁRIAS",
                                                None: "não realizada/não informada"}[verdict])
    lines += ["", "## 2. Validação determinística (ferramentas do projeto)", "",
              f"- Status: **{STATUS_PT.get(v.get('status'), v.get('status'))}**",
              "- Correspondência de bytes: " + {True: "IDÊNTICO", False: "DIVERGENTE",
                                               None: "não verificada"}[v.get("byte_match")]]
    for r in v.get("commands") or []:
        lines.append(f"  - {r['name']} ({r['kind']}): {STATUS_PT.get(r['status'], r['status'])}"
                     + (f" — {r.get('error') or r.get('reason')}" if r.get("error") or r.get("reason") else ""))
    lines += ["", "## Conclusão", ""]
    if v.get("status") == "failed":
        lines.append("**FALHA DE VALIDAÇÃO.** As ferramentas determinísticas reprovaram (montagem, link ou "
                     "bytes divergentes). Isso prevalece sobre a análise de IA, mesmo que ela tenha sido aprovada.")
    elif binary_match:
        lines.append("Correspondência binária comprovada pelos verificadores determinísticos do projeto.")
    else:
        lines.append("Correspondência binária **não verificada**. A análise de IA documenta a função, mas não "
                     "comprova que uma reconstrução gera os mesmos bytes.")
    lines += ["", "## Artefatos", ""] + [f"- [{f}]({f})" for n, f in t.artifacts.items() if n not in ("report",)]
    output = step.get("output", "report.md")
    summary = {
        "task": t.id, "project": p.name, "workflow": t.workflow, "batch": t.batch,
        "functions": [{k: fn.get(k) for k in ("name", "entry", "ranges")} for fn in functions],
        "ai_analysis": {"valid": bool(analysis), "confidence": analysis.get("confidence"),
                        "review_verdict": {True: "approved", False: "changes_requested", None: None}[verdict],
                        "is_proof_of_match": False},
        "validation": {"status": v.get("status"), "byte_match": v.get("byte_match")},
        "binary_match_proven": binary_match,
    }
    t.write_artifact("summary", step.get("summary_output", "summary.json"),
                     json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    t.write_artifact("report", output, "\n".join(lines) + "\n")
    if v.get("status") == "failed" and step.get("fail_on_validation_failure", True):
        return StepResult("fail", "validação determinística falhou (relatório gerado); a análise de IA não "
                                  "substitui a comparação de bytes")
    return StepResult("ok", f"relatório em {t.dir / output}")


HANDLERS = {
    "extract_json": step_extract_json,
    "verify": step_verify,
    "analysis_report": step_analysis_report,
}
