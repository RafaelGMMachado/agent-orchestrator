"""Testes da extensão de análise de funções PS2, lotes e paralelismo.

Nenhum agente externo é chamado: só o backend mock e backends de teste registrados aqui.
Rodar: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_orchestrator import PY, Sandbox, git  # noqa: E402

from orchestrator import batch as batchmod  # noqa: E402
from orchestrator import concurrency  # noqa: E402
from orchestrator import config as cfgmod  # noqa: E402
from orchestrator import function_import as fi  # noqa: E402
from orchestrator.config import ConfigError  # noqa: E402
from orchestrator.function_analysis import validate_function_analysis  # noqa: E402
from orchestrator.integrations import BACKENDS, BackendError  # noqa: E402
from orchestrator.integrations.base import Backend  # noqa: E402
from orchestrator.integrations.mock import mock_function_analysis  # noqa: E402
from orchestrator.main import main as cli_main  # noqa: E402
from orchestrator.main import run_task  # noqa: E402
from orchestrator.state import Task  # noqa: E402
from orchestrator.ui import Console  # noqa: E402
from orchestrator.workflow import Engine  # noqa: E402

WF = "ps2_function_analysis"
VADDR = 0x00100000


def make_elf(code: bytes, vaddr: int = VADDR) -> bytes:
    """ELF32 little-endian mínimo com um PT_LOAD (suficiente para o comparador)."""
    off = 0x100
    ehdr = bytearray(52)
    ehdr[:7] = b"\x7fELF\x01\x01\x01"
    struct.pack_into("<HHIIIIIHHHHHH", ehdr, 16, 2, 8, 1, vaddr, 52, 0, 0, 52, 32, 1, 40, 0, 0)
    phdr = struct.pack("<IIIIIIII", 1, off, vaddr, vaddr, len(code), len(code), 5, 0x10)
    return bytes(ehdr) + phdr + b"\x00" * (off - 52 - 32) + code


class GateBackend(Backend):
    """Backend de teste: demora um pouco (ou espera um evento) e mede quantas chamadas simultâneas houve."""

    gates: dict = {}
    lock = threading.Lock()
    active = 0
    peak = 0
    calls: list = []

    @classmethod
    def reset(cls):
        cls.gates, cls.active, cls.peak, cls.calls = {}, 0, 0, []

    def run(self, req):
        cls = GateBackend
        with cls.lock:
            cls.active += 1
            cls.peak = max(cls.peak, cls.active)
            cls.calls.append((req.task_dir.name, req.step_id, req.mode))
        try:
            gate = cls.gates.get(req.task_dir.name)
            if gate is not None:
                gate.wait(20)
            else:
                time.sleep(float(self.cfg.get("delay", 0.4)))
        finally:
            with cls.lock:
                cls.active -= 1
        if self.role == "analyst":
            return mock_function_analysis(req.prompt, "read_only")
        if self.role == "reviewer":
            return "Revisão de teste.\n\nVEREDITO: APROVADO\n"
        return "Diagnóstico de teste.\n"


class EvilBackend(Backend):
    """Backend que desobedece o modo somente leitura e escreve no repositório."""

    def run(self, req):
        (req.cwd / "src_alterada.s").write_text("nop\n", encoding="utf-8")
        return mock_function_analysis(req.prompt, "read_only")


class PS2Sandbox(Sandbox):
    """Sandbox do test_orchestrator + papel analyst e campos opcionais do projeto."""

    def __init__(self, project_extra: dict | None = None, agents: dict | None = None, engine: dict | None = None,
                 verdicts=None):
        super().__init__(f"{PY} -c \"print('ok')\"", verdicts=verdicts)
        roles = ("planner", "developer", "reviewer", "local", "analyst")
        mock = {"write_files": True}
        if verdicts:
            mock["verdicts"] = list(verdicts)
        cfg = {"agents": {r: {"backend": "mock"} for r in roles},
               "backends": {"mock": mock, "gate": {"delay": 0.4}}, "safety": {"require_distinct_reviewer": True},
               "engine": engine or {}}
        for role, backend in (agents or {}).items():
            cfg["agents"][role] = {"backend": backend}
        (self.root / "config.yaml").write_text(json.dumps(cfg), encoding="utf-8")
        data = {"name": "Demo", "repo": str(self.repo), "test_command": "", **(project_extra or {})}
        (self.root / "projects" / "Demo" / "project.yaml").write_text(json.dumps(data), encoding="utf-8")

    @property
    def project(self):
        return cfgmod.load_project("Demo", self.root)

    def make_tasks(self, n: int = 1, dry_run: bool = False, workflow: str = WF, **kw):
        records = [fi.FunctionRecord(name=f"FUN_{VADDR + 0x10 * i:08x}", entry=VADDR + 0x10 * i,
                                     ranges=[(VADDR + 0x10 * i, VADDR + 0x10 * i + 0x10)]) for i in range(n)]
        return fi.create_function_tasks(self.project, records, workflow=workflow, dry_run=dry_run,
                                        source="teste", **kw)

    def engine_for(self, task):
        project = self.project
        cfg = cfgmod.config_for_project(cfgmod.load_config(self.root), project)
        return Engine(cfg, project, cfgmod.load_workflow(task.workflow, self.root), task,
                      Console(interactive=False, auto_approve=True, quiet_stream=True))


class ExtensionTestCase(unittest.TestCase):
    def setUp(self):
        GateBackend.reset()
        concurrency.reset_usage()
        BACKENDS["gate"] = GateBackend
        BACKENDS["evil"] = EvilBackend
        self.sandboxes = []

    def tearDown(self):
        for gate in GateBackend.gates.values():
            gate.set()
        BACKENDS.pop("gate", None)
        BACKENDS.pop("evil", None)
        for sb in self.sandboxes:
            sb.cleanup()

    def sandbox(self, **kw) -> PS2Sandbox:
        sb = PS2Sandbox(**kw)
        self.sandboxes.append(sb)
        return sb


# ===================================================== 2. compatibilidade
class CompatibilityTests(ExtensionTestCase):
    def test_shipped_projects_and_workflows_load_with_defaults(self):
        for name in cfgmod.list_projects(ROOT):
            p = cfgmod.load_project(name, ROOT)
            cfgmod.config_for_project(cfgmod.load_config(ROOT), p)
            if p.vars or p.verification or p.read_only_paths or p.max_parallel_tasks > 1:
                continue  # projeto que já usa os campos novos
            self.assertEqual((p.vars, p.verification, p.read_only_paths), ({}, {}, []), name)  # projetos antigos não ganham nada novo
            self.assertEqual(p.max_parallel_tasks, 1, name)
        for name in ("feature_development", "bug_fix", "code_review", "reverse_engineering"):
            wf = cfgmod.load_workflow(name, ROOT)
            self.assertNotIn("access", wf)  # o workflow de engenharia reversa existente segue igual

    def test_old_task_state_without_new_fields_loads_and_saves(self):
        sb = self.sandbox()
        d = sb.project.tasks_dir / "20260101-000000-antiga"
        d.mkdir(parents=True)
        old = {"id": d.name, "project": "Demo", "workflow": "feature_development", "request": "x",
               "status": "paused", "current_step": "plan", "visits": {}, "history": [], "artifacts": {},
               "feedback": {}, "last_failure": "", "branch": None, "base_branch": None, "base_commit": None,
               "merged": False, "dry_run": True, "created_at": "2026-01-01T00:00:00",
               "updated_at": "2026-01-01T00:00:00"}
        (d / "state.json").write_text(json.dumps(old), encoding="utf-8")
        t = Task.load(d)
        self.assertEqual((t.params, t.validation, t.batch), ({}, {}, ""))
        t.save()
        self.assertEqual(Task.load(d).status, "paused")

    def test_write_workflows_keep_original_handlers(self):
        sb = self.sandbox()
        eng = sb.engine()
        self.assertEqual(eng.handlers["agent"].__func__, Engine._step_agent)
        self.assertEqual(eng.handlers["command"].__func__, Engine._step_command)

    def test_feature_development_still_runs_to_merge(self):
        sb = self.sandbox(project_extra={"test_command": f"{PY} -c \"print('ok')\""})
        eng = sb.engine()
        self.assertEqual(eng.run(), "paused")
        self.assertEqual(eng.task.current_step, "merge")


# ===================================================== 3. dry-run e mock
class NewWorkflowTests(ExtensionTestCase):
    def test_dry_run(self):
        sb = self.sandbox()
        _, (task,) = sb.make_tasks(dry_run=True)
        self.assertEqual(sb.engine_for(task).run(), "done")
        self.assertEqual(task.validation["status"], "dry_run")
        data = json.loads(task.read_artifact("analysis_data"))
        self.assertEqual(data["schema"], "ps2_function_analysis/1")
        self.assertIn("NÃO é prova", task.read_artifact("report"))

    def test_mock_backend_full_run(self):
        sb = self.sandbox()
        _, (task,) = sb.make_tasks()
        self.assertEqual(sb.engine_for(task).run(), "done")
        for art in ("function_context", "analysis", "analysis_data", "review", "verification", "report", "summary"):
            self.assertIn(art, task.artifacts, art)
        self.assertIn("orq:function=FUN_00100000@0x00100000", task.read_artifact("function_context"))
        self.assertEqual(task.validation["status"], "not_configured")
        summary = json.loads(task.read_artifact("summary"))
        self.assertFalse(summary["ai_analysis"]["is_proof_of_match"])
        self.assertFalse(summary["binary_match_proven"])
        self.assertIn("não verificada", task.read_artifact("report"))

    def test_propose_mode_keeps_proposals_and_read_only_mode_drops_them(self):
        data = json.loads(mock_function_analysis("orq:function=F@0x10", "propose").split("```json\n")[1].split("```")[0])
        kept, errors, _ = validate_function_analysis(dict(data), "propose")
        self.assertFalse(errors)
        self.assertEqual(len(kept["proposals"]), 1)
        dropped, errors, warnings = validate_function_analysis(dict(data), "read_only")
        self.assertEqual(dropped["proposals"], [])
        self.assertTrue(warnings)

    def test_invalid_structured_analysis_goes_back_to_analyst(self):
        bad = {"summary": "x", "facts": [{"statement": "sem evidência"}], "hypotheses": [], "questions": [],
               "confidence": "talvez"}
        _, errors, _ = validate_function_analysis(bad)
        self.assertTrue(any("sem evidência" in e for e in errors))
        self.assertTrue(any("confidence" in e for e in errors))

    def test_task_agents_override_and_independent_reviewer(self):
        sb = self.sandbox()
        _, (task,) = sb.make_tasks(agents={"analyst": {"backend": "gate"}, "reviewer": {"backend": "gate"}})
        eng = sb.engine_for(task)
        self.assertEqual(eng.agent("analyst").backend.name, "gate")
        with self.assertRaises(BackendError):  # revisor não pode ser o mesmo backend do analista
            eng.agent("reviewer")
        with self.assertRaises(ConfigError):
            fi.make_agents_param("inexistente", None)


# ===================================================== 4. importação
class ImportTests(unittest.TestCase):
    def test_headerless_ghidra_ranges_with_multiple_ranges(self):
        text = ("00323c80\tFUN_00323c80\t00323c80\t00323ffb\n00323c80\tFUN_00323c80\t00325cb8\t00325ce7\n"
                "00325ce8\tFUN_00325ce8\t00325ce8\t00325d03\t28\n")
        recs = fi.parse_function_list(text)
        self.assertEqual([r.name for r in recs], ["FUN_00323c80", "FUN_00325ce8"])
        self.assertEqual(recs[0].ranges, [(0x323C80, 0x323FFC), (0x325CB8, 0x325CE8)])
        self.assertEqual(recs[1].size, 28)

    def test_five_column_span_rows_of_non_contiguous_functions(self):
        span = "00323c80\tFUN_00323c80\t00323c80\t00325ce7\t940\n"
        real = "00323c80\tFUN_00323c80\t00323c80\t00323ffb\n00323c80\tFUN_00323c80\t00325cb8\t00325ce7\n"
        (rec,) = fi.parse_function_list(span + real)  # soma das faixas reais = 940: ok
        self.assertEqual(rec.size, 940)
        with self.assertRaisesRegex(fi.FunctionListError, "não contígua"):
            fi.parse_function_list(span)  # análise: sem faixas reais não dá para usar
        (lenient,) = fi.parse_function_list(span, strict=False)  # trechos: extensão conservadora
        self.assertEqual(lenient.ranges, [(0x323C80, 0x325CE8)])
        with self.assertRaisesRegex(fi.FunctionListError, "soma das faixas"):
            fi.parse_function_list(span.replace("940", "900") + real)

    def test_literal_backslash_t_separator(self):
        recs = fi.parse_function_list("0031c208\\tFUN_0031c208\\t0031c208\\t0031c24b\\t68\n")
        self.assertEqual(recs[0].ranges, [(0x31C208, 0x31C24C)])

    def test_csv_with_header_and_size(self):
        text = '"Name","Location","Function Signature","Function Size"\n"FUN_a","ram:00102d40","void FUN_a(void)","64"\n'
        (rec,) = fi.parse_function_list(text)
        self.assertEqual((rec.entry, rec.size, rec.signature), (0x102D40, 64, "void FUN_a(void)"))

    def test_json_formats(self):
        text = json.dumps({"functions": [{"name": "f", "ranges": [["0x100", "0x110"]], "notes": "n",
                                          "disassembly": "  100:\tjr ra"}]})
        (rec,) = fi.parse_function_list(text, "json")
        self.assertEqual((rec.ranges, rec.notes), ([(0x100, 0x110)], "n"))

    def test_empty_and_header_only(self):
        with self.assertRaisesRegex(fi.FunctionListError, "vazio"):
            fi.parse_function_list("  \n")
        with self.assertRaisesRegex(fi.FunctionListError, "nenhuma função"):
            fi.parse_function_list("name,start,end\n")

    def test_malformed_inputs_report_every_problem(self):
        text = "name,start,end\nok,0x100,0x110\nruim,0xZZ,0x10\ninvertida,0x200,0x100\ndesalinhada,0x301,0x310\nsemfim,0x400,\n"
        with self.assertRaises(fi.FunctionListError) as ctx:
            fi.parse_function_list(text, source="lista.csv")
        msg = str(ctx.exception)
        self.assertIn("nada foi importado", msg)
        for frag in ("linha 3 (ruim)", "invertida", "alinhada a 4", "linha 6 (semfim)"):
            self.assertIn(frag, msg)
        with self.assertRaisesRegex(fi.FunctionListError, "sobrepostas"):
            fi.parse_function_list("name,start,end\na,0x100,0x120\nb,0x110,0x130\n")
        with self.assertRaisesRegex(fi.FunctionListError, "3 colunas|achei 3"):
            fi.parse_function_list("a\tb\tc\n")
        with self.assertRaisesRegex(fi.FunctionListError, "JSON inválido"):
            fi.parse_function_list("[{", "json")
        with self.assertRaisesRegex(fi.FunctionListError, "coluna de nome"):
            fi.parse_function_list("start,end\n0x100,0x110\n")

    def test_listing_slice_derived_calls_and_binary_refused(self):
        sb = PS2Sandbox()
        try:
            listing = sb.tmp / "listing.txt"
            listing.write_text(
                "00100000 <.text>:\n  100000:\t3c020040 \tlui\tv0,0x40\n  100004:\t0c040010 \tjal\t0x100040\n"
                "  100008:\t8c430010 \tlw\tv1,16(v0)\n  10000c:\t03e00008 \tjr\tra\n  100040:\t00000000 \tnop\n",
                encoding="utf-8")
            symbols = sb.tmp / "mapa.csv"
            symbols.write_text("ENDEREÇO;RÓTULO;DESCRIÇÃO\n400010;Vida do jogador;[32-bit]\n", encoding="utf-8")
            recs = [fi.FunctionRecord("FUN_00100000", 0x100000, [(0x100000, 0x100010)]),
                    fi.FunctionRecord("FUN_00100040", 0x100040, [(0x100040, 0x100044)])]
            _, tasks = fi.create_function_tasks(sb.project, recs, workflow=WF, listing=listing,
                                                symbols_file=symbols, source="t")
            ctx = tasks[0].read_artifact("function_context")
            self.assertIn("jr\tra", ctx)
            self.assertNotIn("100040:", ctx)  # só as linhas da própria função
            self.assertIn("FUN_00100040 (0x00100040)", ctx)
            self.assertIn("0x00400010 — mapa externo (HIPÓTESE, confirmar): Vida do jogador", ctx)
            iso = sb.tmp / "jogo.iso"
            iso.write_bytes(b"CD001")
            with self.assertRaisesRegex(fi.FunctionListError, "não pode ir para prompts"):
                fi.create_function_tasks(sb.project, recs, workflow=WF, listing=iso, source="t")
        finally:
            sb.cleanup()

    def test_cli_import_check_and_batch(self):
        sb = PS2Sandbox()
        try:
            lst = sb.tmp / "lista.tsv"
            lst.write_text("00100000\tFUN_a\t00100000\t0010000f\n00100010\tFUN_b\t00100010\t0010001f\n",
                           encoding="utf-8")
            root = str(sb.root)
            self.assertEqual(cli_main(["--root", root, "funcoes", "importar", str(lst), "-p", "Demo", "--check"]), 0)
            self.assertFalse(sb.project.tasks_dir.exists())
            self.assertEqual(cli_main(["--root", root, "funcoes", "importar", str(lst), "-p", "Demo",
                                       "--grupo", "2", "--dry-run"]), 0)
            (b,) = batchmod.list_batches(sb.root, "Demo")
            (task,) = batchmod.batch_tasks(sb.root, b)
            self.assertEqual(len(task.params["functions"]), 2)
            self.assertEqual(cli_main(["--root", root, "lote", "run", "last", "-p", "Demo", "--non-interactive"]), 0)
            self.assertEqual(Task.load(task.dir).status, "done")
            bad = sb.tmp / "vazia.csv"
            bad.write_text("", encoding="utf-8")
            self.assertEqual(cli_main(["--root", root, "funcoes", "importar", str(bad), "-p", "Demo"]), 2)
        finally:
            sb.cleanup()


# ===================================================== 5/6/10. paralelismo
class ParallelTests(ExtensionTestCase):
    def test_parallel_respects_project_limit_and_isolated_dirs(self):
        sb = self.sandbox(project_extra={"parallel": {"max_tasks": 2}}, agents={"analyst": "gate"})
        _, tasks = sb.make_tasks(4)
        results = batchmod.run_batch(sb.root, tasks, run_task, parallel=4, log=lambda *_: None)
        self.assertEqual(set(results.values()), {"done"})
        self.assertEqual(GateBackend.peak, 2)  # 4 pedidas, projeto permite 2
        dirs = {Task.load(t.dir).dir for t in tasks}
        self.assertEqual(len(dirs), 4)
        for t in tasks:  # cada tarefa só escreveu na própria pasta
            for f in Task.load(t.dir).artifacts.values():
                self.assertTrue((t.dir / f).is_file())
        self.assertEqual(git(sb.repo, "status", "--porcelain"), "")

    def test_backend_concurrency_limit(self):
        sb = self.sandbox(project_extra={"parallel": {"max_tasks": 3}}, agents={"analyst": "gate"},
                          engine={"max_concurrent_per_backend": {"gate": 1}})
        _, tasks = sb.make_tasks(3)
        batchmod.run_batch(sb.root, tasks, run_task, parallel=3, log=lambda *_: None)
        self.assertEqual(GateBackend.peak, 1)

    def test_serial_is_default(self):
        sb = self.sandbox(agents={"analyst": "gate"})  # sem "parallel": padrão 1
        _, tasks = sb.make_tasks(3)
        msgs = []
        results = batchmod.run_batch(sb.root, tasks, run_task, parallel=3, log=msgs.append,
                                     console=Console(interactive=False, auto_approve=True, quiet_stream=True))
        self.assertEqual(set(results.values()), {"done"})
        self.assertEqual(GateBackend.peak, 1)
        self.assertTrue(any("usando 1" in m for m in msgs))
        order = [c[0] for c in GateBackend.calls]
        self.assertEqual(order, sorted(order))  # na ordem do lote, uma de cada vez

    def test_pause_and_resume_one_parallel_task_does_not_touch_the_other(self):
        sb = self.sandbox(project_extra={"parallel": {"max_tasks": 2}}, agents={"analyst": "gate"})
        _, (a, b) = sb.make_tasks(2)
        GateBackend.gates[a.id] = threading.Event()
        th = threading.Thread(target=batchmod.run_batch, args=(sb.root, [a, b], run_task),
                              kwargs={"parallel": 2, "log": lambda *_: None})
        th.start()
        deadline = time.time() + 20
        while not any(c[0] == a.id for c in GateBackend.calls) and time.time() < deadline:
            time.sleep(0.05)
        Task.load(a.dir).request_control("pause")
        GateBackend.gates[a.id].set()
        th.join(30)
        a_state, b_state = Task.load(a.dir), Task.load(b.dir)
        self.assertEqual(b_state.status, "done")
        self.assertEqual(a_state.status, "paused")
        self.assertEqual(a_state.current_step, "structure")  # a análise terminou e foi preservada
        self.assertIn("pausa pedida", a_state.pause_reason)
        b_raw = (b.dir / "state.json").read_bytes()
        del GateBackend.gates[a.id]
        self.assertEqual(sb.engine_for(Task.load(a.dir)).run(), "done")
        a_done = Task.load(a.dir)
        self.assertEqual(sum(1 for h in a_done.history if h["step"] == "analyze" and h["event"] == "ok"), 1)
        self.assertEqual((b.dir / "state.json").read_bytes(), b_raw)  # B intocada

    def test_cancel_and_pause_cli_for_idle_tasks(self):
        sb = self.sandbox()
        _, (a, b) = sb.make_tasks(2)
        root = str(sb.root)
        self.assertEqual(cli_main(["--root", root, "pause", a.id]), 0)
        self.assertEqual(cli_main(["--root", root, "cancel", b.id]), 0)
        self.assertEqual((Task.load(a.dir).status, Task.load(b.dir).status), ("paused", "cancelled"))

    def test_isolation_rules(self):
        sb = self.sandbox()
        p = sb.project
        ro = cfgmod.load_workflow(WF, sb.root)
        wr = cfgmod.load_workflow("ps2_function_apply", sb.root)
        self.assertEqual(batchmod.isolation_of(p, ro), "read_only")
        self.assertEqual(batchmod.isolation_of(p, wr), "exclusive")
        p.worktrees_dir = str(sb.repo / "wt")  # dentro do repo: apareceria no git status dos outros
        self.assertEqual(batchmod.isolation_of(p, wr), "exclusive")
        p.worktrees_dir = str(sb.tmp / "wt")
        self.assertEqual(batchmod.isolation_of(p, wr), "worktree")
        s1 = batchmod.TaskSlot("a", "Demo", "worktree", {"src:x.s"})
        self.assertIn("x.s", batchmod.conflict(batchmod.TaskSlot("b", "Demo", "worktree", {"src:x.s"}), [s1], 3))
        self.assertIsNone(batchmod.conflict(batchmod.TaskSlot("b", "Demo", "worktree", {"src:y.s"}), [s1], 3))
        self.assertIn("sozinha", batchmod.conflict(batchmod.TaskSlot("b", "Demo", "exclusive"), [s1], 3))
        self.assertIn("uma tarefa por vez", batchmod.conflict(batchmod.TaskSlot("b", "Demo", "read_only"), [s1], 1))
        # O workflow de aplicação compartilha a trava dos arquivos de integração.
        _, (t1, t2) = sb.make_tasks(2, workflow="ps2_function_apply")
        a, b = batchmod.slot_for(t1, p, wr), batchmod.slot_for(t2, p, wr)
        self.assertIn("integracao:Demo", a.locks & b.locks)

    def test_parallel_worktrees_are_distinct(self):
        sb = self.sandbox()
        p = sb.project
        p.worktrees_dir = str(sb.tmp / "worktrees")
        tasks = [Task.create(p.tasks_dir, "Demo", "feature_development", f"tarefa {i}", task_id=f"t{i}") for i in range(2)]
        paths = set()
        for t in tasks:
            eng = Engine(cfgmod.load_config(sb.root), p, cfgmod.load_workflow("feature_development", sb.root), t,
                         Console(interactive=False, quiet_stream=True))
            self.assertEqual(eng._step_git_branch({"id": "branch", "type": "git_branch"}).status, "ok")
            paths.add(t.worktree)
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(Path(x).is_dir() for x in paths))
        self.assertEqual(git(sb.repo, "branch", "--show-current"), "main")

    def test_web_runner_keeps_one_task_per_project_by_default(self):
        from orchestrator.webui import Runner

        for extra, allowed in (({}, False), ({"parallel": {"max_tasks": 2}}, True)):
            GateBackend.reset()
            sb = self.sandbox(project_extra=extra, agents={"analyst": "gate"})
            _, (a, b) = sb.make_tasks(2)
            GateBackend.gates[a.id] = threading.Event()
            runner = Runner(sb.root)
            runner.start(a)
            try:
                if allowed:
                    runner.start(b)
                else:
                    with self.assertRaisesRegex(ValueError, "já tem uma tarefa em execução"):
                        runner.start(b)
            finally:
                GateBackend.gates[a.id].set()
                for run in runner.runs.values():
                    run["thread"].join(20)


# ===================================================== 7. somente leitura
class ReadOnlyTests(ExtensionTestCase):
    def test_read_only_workflow_rejects_write_steps(self):
        base = {"name": "x", "access": "read_only"}
        with self.assertRaisesRegex(ConfigError, "mode: write"):
            cfgmod.validate_workflow({**base, "steps": [{"id": "a", "type": "agent", "role": "developer", "mode": "write"}]})
        with self.assertRaisesRegex(ConfigError, "não é permitida"):
            cfgmod.validate_workflow({**base, "steps": [{"id": "b", "type": "git_branch"}]})

    def test_developer_role_is_forced_to_read_only(self):
        sb = self.sandbox()
        wf = {"name": "ro_dev", "access": "read_only",
              "steps": [{"id": "dev", "type": "agent", "role": "developer", "output": "dev.md"}]}
        (sb.root / "workflows" / "ro_dev.yaml").write_text(json.dumps(wf), encoding="utf-8")
        task = Task.create(sb.project.tasks_dir, "Demo", "ro_dev", "documentar")
        self.assertEqual(sb.engine_for(task).run(), "done")
        self.assertFalse((sb.repo / "MOCK_CHANGE.md").exists())  # o mock só escreve em modo write
        self.assertEqual(git(sb.repo, "status", "--porcelain"), "")

    def test_agent_that_writes_anyway_is_caught(self):
        sb = self.sandbox(agents={"analyst": "evil"})
        _, (task,) = sb.make_tasks()
        self.assertEqual(sb.engine_for(task).run(), "paused")
        self.assertIn("VIOLAÇÃO de somente leitura", task.pause_reason)
        self.assertIn("src_alterada.s", task.pause_reason)
        self.assertEqual(task.params["read_only_violation"], ["src_alterada.s"])

    def test_read_only_paths_cover_ignored_files(self):
        sb = self.sandbox(project_extra={"read_only_paths": ["local-data/**"]}, agents={"analyst": "evil"})
        (sb.repo / ".gitignore").write_text("local-data/\nsrc_alterada.s\n", encoding="utf-8")
        git(sb.repo, "add", "-A")
        git(sb.repo, "commit", "-q", "-m", "ignore")
        (sb.repo / "local-data").mkdir()
        ref = sb.repo / "local-data" / "ref.elf"
        ref.write_bytes(b"x")

        class Toucher(Backend):
            def run(self, req):
                ref.write_bytes(b"yy")
                return mock_function_analysis(req.prompt, "read_only")

        BACKENDS["evil"] = Toucher
        _, (task,) = sb.make_tasks()
        self.assertEqual(sb.engine_for(task).run(), "paused")
        self.assertIn("ref.elf", task.pause_reason)


# ===================================================== 8/9. verificação determinística
class VerificationTests(ExtensionTestCase):
    CODE = bytes(range(64))

    def _sandbox(self, candidate: bytes, extra_cmds=None, verdicts=None):
        sb = self.sandbox(verdicts=verdicts, project_extra={})
        (sb.tmp / "ref.elf").write_bytes(make_elf(self.CODE))
        (sb.tmp / "cand.elf").write_bytes(make_elf(candidate))
        cmds = list(extra_cmds or []) + [{
            "name": "compare", "kind": "compare", "builtin": "compare_bytes",
            "reference": "{{project.vars.ref}}", "candidate": "{{project.vars.cand}}", "writes": "none"}]
        data = {"name": "Demo", "repo": str(sb.repo), "vars": {"ref": str(sb.tmp / "ref.elf"),
                                                              "cand": str(sb.tmp / "cand.elf")},
                "verification": {"commands": cmds}}
        (sb.root / "projects" / "Demo" / "project.yaml").write_text(json.dumps(data), encoding="utf-8")
        return sb

    def test_commands_recorded_separately_from_ai(self):
        sb = self._sandbox(self.CODE, extra_cmds=[
            {"name": "export", "kind": "export", "writes": "task",
             "command": f"{PY} -c \"open('ghidra.txt','w').write('x'); print('exportado')\""},
            {"name": "build", "kind": "build", "command": f"{PY} -c \"open('lixo.o','w')\""},  # writes: repo
        ])
        _, (task,) = sb.make_tasks()
        self.assertEqual(sb.engine_for(task).run(), "done")
        v = json.loads(task.read_artifact("verification_data")) if "verification_data" in task.artifacts else \
            json.loads((task.dir / "verification.json").read_text(encoding="utf-8"))
        by = {c["name"]: c for c in v["commands"]}
        self.assertEqual(by["export"]["status"], "passed")
        self.assertTrue((task.dir / "ghidra.txt").exists())  # escreveu só na pasta da tarefa
        self.assertEqual(by["build"]["status"], "skipped")  # escreveria no repo: não roda aqui
        self.assertFalse((sb.repo / "lixo.o").exists())
        self.assertEqual(by["compare"]["status"], "passed")
        self.assertEqual((v["status"], v["byte_match"]), ("passed", True))
        analysis = json.loads(task.read_artifact("analysis_data"))
        self.assertNotIn("byte_match", json.dumps(analysis))  # IA e verificadores em arquivos separados
        summary = json.loads(task.read_artifact("summary"))
        self.assertTrue(summary["binary_match_proven"])
        self.assertFalse(summary["ai_analysis"]["is_proof_of_match"])

    def test_byte_divergence_fails_validation_even_if_ai_approves(self):
        cand = bytearray(self.CODE)
        cand[5] ^= 0xFF
        sb = self._sandbox(bytes(cand), verdicts=["APROVADO"])
        _, (task,) = sb.make_tasks()
        self.assertEqual(sb.engine_for(task).run(), "failed")
        task = Task.load(task.dir)
        self.assertIn("VEREDITO: APROVADO", task.read_artifact("review"))
        self.assertEqual((task.validation["status"], task.validation["byte_match"]), ("failed", False))
        self.assertIn("validation_diagnosis", task.artifacts)  # encaminhada ao diagnóstico
        report = task.read_artifact("report")
        self.assertIn("FALHA DE VALIDAÇÃO", report)
        self.assertIn("0x00100004", task.read_artifact("verification"))
        self.assertFalse(json.loads(task.read_artifact("summary"))["binary_match_proven"])

    def test_missing_candidate_can_be_skipped(self):
        sb = self._sandbox(self.CODE)
        data = json.loads((sb.root / "projects" / "Demo" / "project.yaml").read_text(encoding="utf-8"))
        data["vars"]["cand"] = str(sb.tmp / "nao_existe.elf")
        data["verification"]["commands"][0]["missing"] = "skip"
        (sb.root / "projects" / "Demo" / "project.yaml").write_text(json.dumps(data), encoding="utf-8")
        _, (task,) = sb.make_tasks()
        self.assertEqual(sb.engine_for(task).run(), "done")
        self.assertEqual(task.validation["status"], "skipped")
        self.assertIsNone(task.validation["byte_match"])

    def test_merge_requires_passed_validation(self):
        sb = self.sandbox()
        _, (task,) = sb.make_tasks(workflow="ps2_function_apply")
        eng = sb.engine_for(task)
        task.validation = {"status": "failed"}
        task.branch = "funcao/x"  # com git e branch: o bloqueio vale
        result = eng._step_merge({"id": "merge", "type": "merge", "require_validation": True})
        self.assertEqual(result.status, "pause")
        self.assertIn("merge bloqueado", result.message)


class BackendSplitTests(ExtensionTestCase):
    def _tasks(self, sb, n):
        return [Task.create(sb.project.tasks_dir, "Demo", "ps2_function_analysis", f"tarefa {i}",
                            task_id=f"t{i:02d}") for i in range(n)]

    def test_parse_backends(self):
        self.assertEqual(batchmod.parse_backends("codex:3, claude:2"), {"codex": 3, "claude": 2})
        self.assertEqual(batchmod.parse_backends("codex"), {"codex": 1})
        self.assertEqual(batchmod.parse_backends(""), {})
        for bad in ("codex:x", "codex:0", ":2"):
            with self.assertRaises(ConfigError):
                batchmod.parse_backends(bad)

    def test_tasks_are_split_and_each_backend_respects_its_slots(self):
        import threading as th
        import time as tm

        sb = self.sandbox(project_extra={"parallel": {"max_tasks": 3}})
        tasks = self._tasks(sb, 7)
        lock = th.Lock()
        now: dict = {}
        peak: dict = {}
        used = []

        def runner(root, task, console):
            b = task.params["agents"]["developer"]["backend"]
            with lock:
                now[b] = now.get(b, 0) + 1
                peak[b] = max(peak.get(b, 0), now[b])
                used.append(b)
            tm.sleep(0.05)
            with lock:
                now[b] -= 1
            task.status = "done"
            task.save()
            return "done"

        results = batchmod.run_batch(sb.root, tasks, runner, backends={"a": 2, "b": 1}, log=lambda *_: None)
        self.assertEqual(set(results.values()), {"done"})
        self.assertEqual(set(used), {"a", "b"})
        self.assertLessEqual(peak["a"], 2)
        self.assertLessEqual(peak["b"], 1)
        for t in tasks:  # escolha gravada na tarefa (resume mantém o mesmo backend)
            self.assertIn(Task.load(t.dir).params["agents"]["developer"]["backend"], ("a", "b"))

    def test_task_keeps_backend_from_previous_run(self):
        task = Task.create(self.sandbox().project.tasks_dir, "Demo", "ps2_function_analysis", "x",
                           params={"agents": {"developer": {"backend": "b"}}})
        self.assertEqual(batchmod.assign_backend(task, "developer", {"a": 2, "b": 1}, {}), "b")
        self.assertIsNone(batchmod.assign_backend(task, "developer", {"a": 2, "b": 1}, {"b": 1}))

    def test_batch_rereads_tasks_and_skips_those_handled_elsewhere(self):
        sb = self.sandbox(project_extra={"parallel": {"max_tasks": 2}})
        done, locked, free = self._tasks(sb, 3)
        on_disk = Task.load(done.dir)
        on_disk.status = "done"
        on_disk.save()  # outro processo já terminou; a cópia em memória ainda diz "new"
        (locked.dir / ".lock").write_text(json.dumps({"pid": os.getppid()}), encoding="utf-8")
        ran = []

        def runner(root, task, console):
            ran.append(task.id)
            return "done"

        for parallel in (1, 2):
            ran.clear()
            batchmod.run_batch(sb.root, [done, locked, free], runner, parallel=parallel, log=lambda *_: None)
            self.assertEqual(ran, [free.id])


# ============================================ fase de dados (seções do ELF)


if __name__ == "__main__":
    unittest.main()
