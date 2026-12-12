"""Testes do orquestrador com agentes simulados (mock) e um repositório git temporário.

Rodar: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orchestrator import config as cfgmod  # noqa: E402
from orchestrator import miniyaml  # noqa: E402
from orchestrator.config import ConfigError  # noqa: E402
from orchestrator.state import Task  # noqa: E402
from orchestrator.templating import render  # noqa: E402
from orchestrator.ui import Console  # noqa: E402
from orchestrator.workflow import Engine, architecture_changed, parse_verdict  # noqa: E402

PY = f'"{sys.executable}"'


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def copy_workflows(src: Path, dst: Path) -> None:
    """Copia workflows/ e projects/*/workflows/ (workflows de projeto, em repositório privado)."""
    shutil.copytree(src / "workflows", dst / "workflows")
    for pw in sorted((src / "projects").glob("*/workflows")):
        shutil.copytree(pw, dst / "projects" / pw.parent.name / "workflows")


class Sandbox:
    """Raiz temporária do orquestrador + repositório git do projeto."""

    def __init__(self, test_command: str, verdicts=None, protected=None, write_target="MOCK_CHANGE.md"):
        self.tmp = Path(tempfile.mkdtemp(prefix="orq-test-"))
        self.root = self.tmp / "orq"
        self.repo = self.tmp / "repo"
        copy_workflows(ROOT, self.root)
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "README.md").write_text("repo\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")

        mock = {"write_files": True, "write_target": write_target}
        if verdicts:
            mock["verdicts"] = list(verdicts)
        cfg = {
            "agents": {r: {"backend": "mock"} for r in ("planner", "developer", "reviewer", "local")},
            "backends": {"mock": mock},
            "safety": {"require_distinct_reviewer": True},
        }
        (self.root / "config.yaml").write_text(json.dumps(cfg), encoding="utf-8")
        pdir = self.root / "projects" / "Demo"
        pdir.mkdir(parents=True)
        (pdir / "project.yaml").write_text(
            json.dumps({
                "name": "Demo", "repo": str(self.repo), "test_command": test_command,
                "protected_paths": protected or [],
            }),
            encoding="utf-8",
        )

    def engine(self, workflow="feature_development", task=None):
        cfg = cfgmod.load_config(self.root)
        project = cfgmod.load_project("Demo", self.root)
        wf = cfgmod.load_workflow(workflow, self.root)
        task = task or Task.create(project.tasks_dir, "Demo", workflow, "Adicionar recurso de teste")
        console = Console(interactive=False, auto_approve=True, quiet_stream=True)
        return Engine(cfg, project, wf, task, console)

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TemplatingTests(unittest.TestCase):
    def test_render_values_and_defaults(self):
        ctx = {"a": {"b": "x"}, "empty": ""}
        self.assertEqual(render("{{a.b}}-{{ empty | padrão }}-{{missing}}", ctx), "x-padrão-")

    def test_code_braces_untouched(self):
        self.assertEqual(render("int f() { return 1; }", {}), "int f() { return 1; }")



SAMPLE_YAML = """\
a: 1  # comentário
b: 'x # não é comentário'
lst: ["a", b,
      'c']
empty: []
n: null
flag: true
nested:
  k: v
  items:
    - "q/**"
    - plain
steps:
  - id: s1
    prompt: |
      linha 1

      ## não é comentário
    next: end
  - id: s2
"""


class MiniYamlTests(unittest.TestCase):
    def test_subset(self):
        doc = miniyaml.loads(SAMPLE_YAML)
        self.assertEqual(doc["a"], 1)
        self.assertEqual(doc["b"], "x # não é comentário")
        self.assertEqual(doc["lst"], ["a", "b", "c"])
        self.assertEqual(doc["empty"], [])
        self.assertIsNone(doc["n"])
        self.assertIs(doc["flag"], True)
        self.assertEqual(doc["nested"], {"k": "v", "items": ["q/**", "plain"]})
        self.assertEqual(doc["steps"][0]["prompt"], "linha 1\n\n## não é comentário\n")
        self.assertEqual(doc["steps"][0]["next"], "end")
        self.assertEqual(doc["steps"][1], {"id": "s2"})

    def test_shipped_files_parse(self):
        files = [ROOT / "config.yaml", *ROOT.glob("workflows/*.yaml"), *ROOT.glob("projects/*/project.yaml")]
        for f in files:
            self.assertIsInstance(miniyaml.loads(f.read_text(encoding="utf-8")), dict, f)
        cfg = miniyaml.loads((ROOT / "config.yaml").read_text(encoding="utf-8"))
        ro = cfg["backends"]["claude"]["read_only_args"]
        self.assertTrue(ro[1].startswith("Read,Grep,Glob,WebSearch,WebFetch"))
        self.assertIn("Bash(git diff:*)", ro[1])
        self.assertIn("Edit", ro[3])
        self.assertNotIn("Bash", ro[3])
        self.assertEqual(cfg["safety"]["sensitive_data_guard"]["patterns"][0], r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b")


class ParsingTests(unittest.TestCase):
    def test_verdict(self):
        self.assertTrue(parse_verdict("ok\nVEREDITO: APROVADO"))
        self.assertFalse(parse_verdict("VEREDITO: **ALTERAÇÕES_NECESSÁRIAS**"))
        self.assertFalse(parse_verdict("VEREDITO: APROVADO\n...\nVEREDITO: ALTERACOES_NECESSARIAS"))
        self.assertIsNone(parse_verdict("sem veredito"))

    def test_architecture_flag(self):
        self.assertTrue(architecture_changed("ARQUITETURA_ALTERADA: SIM"))
        self.assertFalse(architecture_changed("ARQUITETURA_ALTERADA: NAO"))


class EncodingGuardTests(unittest.TestCase):
    def test_detects_mojibake_and_question_marks_but_not_code(self):
        from orchestrator.encoding_guard import find_mojibake
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "ok.md").write_text("Decisão: ação e opção.\n"
                                        "Consulta https://api.github.com/advisories?ecosystem=pip e `a?b`.\n",
                                        encoding="utf-8")
            (repo / "ok.cs").write_text('var x = a?b:c; var y = foo?.Bar; // ação\nvar s = "Não";\n', encoding="utf-8")
            (repo / "bad.md").write_text("linha boa\nDecisÃ£o ruim\n", encoding="utf-8")
            (repo / "bad2.md").write_text("## Atualiza??o\n", encoding="utf-8")
            (repo / "bad.cs").write_text('var s = "SA�DA"; // f?sica\n', encoding="utf-8")
            (repo / "img.png").write_bytes(b"\x89PNG\xff\xfe")
            hits = find_mojibake(repo, ["ok.md", "ok.cs", "bad.md", "bad2.md", "bad.cs", "img.png", "missing.md"])
            self.assertEqual([h.split(":")[0] for h in hits], ["bad.md", "bad2.md", "bad.cs"])
            self.assertTrue(hits[0].startswith("bad.md:2:"))


class ConfigTests(unittest.TestCase):
    def test_reviewer_must_differ_from_developer(self):
        cfg = cfgmod._deep_merge(cfgmod.DEFAULTS, {"agents": {"reviewer": {"backend": "codex"}}})
        with self.assertRaises(ConfigError):
            cfgmod.validate_config(cfg)

    def test_task_backend_switch_drops_options_of_other_backend(self):
        from orchestrator.workflow import apply_task_agents
        cfg = cfgmod._deep_merge(cfgmod.DEFAULTS, {"agents": {"developer": {
            "backend": "claude", "fallback": "codex", "model": "sonnet", "reasoning_effort": "medium"}}})
        eff = apply_task_agents(cfg, {"developer": {"backend": "codex"}})
        self.assertEqual(eff["agents"]["developer"], {"backend": "codex", "fallback": "claude"})
        same = apply_task_agents(cfg, {"developer": {"backend": "claude", "reasoning_effort": "high"}})
        self.assertEqual(same["agents"]["developer"]["model"], "sonnet")
        self.assertEqual(same["agents"]["developer"]["reasoning_effort"], "high")
        self.assertEqual(cfg["agents"]["developer"]["model"], "sonnet")  # a configuração não é alterada

    def test_shipped_workflows_are_valid(self):
        for name in cfgmod.list_workflows(ROOT):
            cfgmod.load_workflow(name, ROOT)

    def test_shipped_config_is_valid(self):
        cfgmod.load_config(ROOT)

    def test_project_overrides_global_config(self):
        cfg = cfgmod._deep_merge(cfgmod.DEFAULTS, {"agents": {"developer": {"backend": "codex", "reasoning_effort": "high"}},
                                                    "engine": {"max_visits_per_step": 3}})
        project = cfgmod.Project(name="Projeto", dir=Path("."), repo=None,
                                 overrides={"agents": {"developer": {"reasoning_effort": "medium"}},
                                            "engine": {"max_visits_per_step": 5}})
        eff = cfgmod.config_for_project(cfg, project)
        self.assertEqual(eff["agents"]["developer"]["reasoning_effort"], "medium")
        self.assertEqual(eff["agents"]["developer"]["backend"], "codex")  # o resto vem do global
        self.assertEqual(eff["engine"]["max_visits_per_step"], 5)
        self.assertEqual(cfg["engine"]["max_visits_per_step"], 3)  # o global não é alterado
        with self.assertRaises(ConfigError):
            cfgmod.config_for_project(cfg, cfgmod.Project(name="X", dir=Path("."), repo=None, overrides={"repo": "x"}))


class CurrentProjectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="orq-proj-"))
        for name in ("Alfa", "Beta"):
            (self.tmp / "projects" / name).mkdir(parents=True)
            (self.tmp / "projects" / name / "project.yaml").write_text(json.dumps({"name": name}), encoding="utf-8")
        copy_workflows(ROOT, self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_set_get_and_clear(self):
        self.assertIsNone(cfgmod.get_current_project(self.tmp))
        cfgmod.set_current_project("Beta", self.tmp)
        self.assertEqual(cfgmod.get_current_project(self.tmp), "Beta")
        with self.assertRaises(ConfigError):
            cfgmod.set_current_project("NaoExiste", self.tmp)
        cfgmod.set_current_project(None, self.tmp)
        self.assertIsNone(cfgmod.get_current_project(self.tmp))

    def test_cli_uses_current_project_and_scopes_last(self):
        from orchestrator import main as cli
        with self.assertRaises(ConfigError):
            cli.resolve_project(None, self.tmp)  # nenhum projeto escolhido: erro claro
        cfgmod.set_current_project("Alfa", self.tmp)
        self.assertEqual(cli.resolve_project(None, self.tmp), "Alfa")
        self.assertEqual(cli.resolve_project("Beta", self.tmp), "Beta")
        a = cli.new_task(self.tmp, "Alfa", "feature_development", "tarefa do alfa", dry_run=True)
        b = cli.new_task(self.tmp, "Beta", "feature_development", "tarefa do beta", dry_run=True)
        self.assertEqual(cli.find_task(self.tmp, "last", "Alfa").id, a.id)  # não pega a do Beta
        self.assertEqual(cli.find_task(self.tmp, "last").id, b.id)
        self.assertEqual([t.id for t in cli.all_tasks(self.tmp, "Alfa")], [a.id])


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.sb = None

    def tearDown(self):
        if self.sb:
            self.sb.cleanup()

    def test_happy_path_pauses_at_merge(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        eng = self.sb.engine()
        self.assertEqual(eng.run(), "paused")  # merge é crítico: nunca auto-aprovado
        t = eng.task
        self.assertEqual(t.current_step, "merge")
        for art in ("plan", "implementation", "test_results", "review", "report"):
            self.assertIn(art, t.artifacts)
        self.assertEqual(git(self.sb.repo, "rev-parse", "--abbrev-ref", "HEAD"), t.branch)
        self.assertTrue(t.branch.startswith("feature/"))
        self.assertEqual(git(self.sb.repo, "log", "-1", "--format=%s"), "Adicionar recurso de teste")
        self.assertEqual(git(self.sb.repo, "log", "-1", "--format=%s", "main"), "init")  # main intocada

        # retomada (estado recarregado do disco) com aprovação humana do merge
        task = Task.load(t.dir)
        eng2 = self.sb.engine(task=task)
        eng2.console = Console(interactive=True, quiet_stream=True)
        eng2.console.ask_approval = lambda *a, **k: __import__("orchestrator.ui", fromlist=["Decision"]).Decision("approve")
        self.assertEqual(eng2.run(), "done")
        self.assertTrue(eng2.task.merged)
        self.assertTrue((self.sb.repo / "MOCK_CHANGE.md").exists())
        self.assertEqual(git(self.sb.repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")

    def test_review_loop_returns_to_developer(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"", verdicts=["ALTERACOES_NECESSARIAS", "APROVADO"])
        eng = self.sb.engine()
        eng.run()
        self.assertEqual(eng.task.visits["implement"], 2)
        self.assertEqual(eng.task.visits["review"], 2)
        self.assertEqual(eng.task.current_step, "merge")

    def test_failing_tests_go_to_diagnosis_then_pause_at_limit(self):
        self.sb = Sandbox(f"{PY} -c \"import sys; print('boom'); sys.exit(1)\"")
        eng = self.sb.engine()
        self.assertEqual(eng.run(), "paused")
        t = eng.task
        self.assertEqual(t.visits["test"], 3)
        self.assertEqual(t.visits["diagnose"], 3)
        self.assertIn("boom", t.last_failure)
        self.assertNotIn("review", t.artifacts)

    def test_protected_path_requires_human(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"", protected=["original/**"], write_target="original/data.bin")
        eng = self.sb.engine()
        self.assertEqual(eng.run(), "paused")
        self.assertEqual(eng.task.current_step, "implement")
        # nada foi commitado: a alteração aguarda autorização
        self.assertEqual(git(self.sb.repo, "rev-list", "--count", "HEAD"), "1")

    def test_missing_test_command_requires_human(self):
        self.sb = Sandbox("")
        eng = self.sb.engine()
        self.assertEqual(eng.run(), "paused")
        self.assertEqual(eng.task.current_step, "test")

    def test_plan_feedback_accumulates_across_rejections(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        eng = self.sb.engine()
        Decision = __import__("orchestrator.ui", fromlist=["Decision"]).Decision
        answers = iter([Decision("reject", "ponto A"), Decision("reject", "ponto B"), Decision("pause")])
        eng.console = Console(interactive=True, quiet_stream=True)
        eng.console.ask_approval = lambda *a, **k: next(answers)
        self.assertEqual(eng.run(), "paused")
        fb = eng.task.feedback["plan"]
        self.assertIn("Rejeição 1", fb)
        self.assertIn("ponto A", fb)
        self.assertIn("Rejeição 2", fb)
        self.assertIn("ponto B", fb)  # a 2ª rejeição não apagou a 1ª
        self.assertEqual(eng.task.visits["plan"], 3)
        # o prompt do planejador inclui o feedback acumulado e a versão anterior do plano
        from orchestrator.templating import render
        step = eng.by_id["plan"]
        prompt = render(step["prompt"], eng.context(step))
        self.assertIn("ponto A", prompt)
        self.assertIn("ponto B", prompt)
        self.assertIn("Plano (simulado)", prompt)

    def _scripted(self, eng, *actions):
        """Responde às aprovações em sequência: ('approve',) / ('reject', 'texto') / ('close',) / ('pause',)."""
        Decision = __import__("orchestrator.ui", fromlist=["Decision"]).Decision
        answers = iter([Decision(a[0], a[1] if len(a) > 1 else "") for a in actions])
        asked = []

        def ask(message, critical=False, files=None, allow_close=False, labels=None):
            asked.append({"message": message, "allow_close": allow_close, "labels": labels or {}})
            return next(answers)

        eng.console = Console(interactive=True, quiet_stream=True)
        eng.console.ask_approval = ask
        return asked

    def test_merge_can_request_adjustments_and_loops_back(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        eng = self.sb.engine()
        asked = self._scripted(eng, ("approve",), ("reject", "renomear a função X"), ("approve",))
        self.assertEqual(eng.run(), "done")
        t = eng.task
        self.assertTrue(t.merged)
        # o pedido humano zera o limite anti-ciclo: cada etapa do ciclo conta 1 rodada desde o pedido
        self.assertEqual(t.visits["implement"], 1)
        self.assertEqual(t.visits["review"], 1)
        self.assertEqual(t.visits["merge"], 2)  # a do pedido de ajustes + a aprovação final
        log = [h for h in t.history if h["step"] == "implement" and h["event"] == "ok"]
        self.assertEqual(len(log), 2)  # mas o executor rodou duas vezes
        subjects = git(self.sb.repo, "log", "--format=%s", "-3").splitlines()
        self.assertIn("Adicionar recurso de teste (ajustes 1)", subjects)  # numeração pelos commits
        self.assertIn("renomear a função X", t.feedback["human_requests"])
        merge_prompts = [a for a in asked if a["allow_close"]]
        self.assertEqual(merge_prompts[0]["labels"]["reject"], "Pedir ajustes…")
        # executor e revisor recebem os pedidos acumulados
        from orchestrator.templating import render
        for step_id in ("implement", "review"):
            step = eng.by_id[step_id]
            self.assertIn("renomear a função X", render(step["prompt"], eng.context(step)))

    def test_after_two_failed_reviews_human_decides(self):
        # revisor sempre reprova: na 2ª reprovação o desenvolvedor decide seguir para a incorporação
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"", verdicts=["ALTERACOES_NECESSARIAS"] * 5)
        eng = self.sb.engine()
        asked = self._scripted(eng, ("approve",), ("approve",), ("pause",))
        self.assertEqual(eng.run(), "paused")
        t = eng.task
        self.assertEqual(t.current_step, "merge")        # seguiu para a incorporação
        self.assertEqual(t.visits["review"], 2)          # 1 rodada automática + a decisão humana
        self.assertEqual(len([h for h in t.history if h["step"] == "implement" and h["event"] == "ok"]), 2)
        decision = next(a for a in asked if "reprovou 2 vez" in a["message"])
        self.assertEqual(decision["labels"]["approve"], "Seguir para a incorporação")

    def test_after_two_failed_reviews_human_can_send_back_with_comment(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"",
                          verdicts=["ALTERACOES_NECESSARIAS", "ALTERACOES_NECESSARIAS", "APROVADO"])
        eng = self.sb.engine()
        self._scripted(eng, ("approve",), ("reject", "só o item 1 importa"), ("pause",))
        self.assertEqual(eng.run(), "paused")
        t = eng.task
        self.assertEqual(t.current_step, "merge")
        self.assertIn("só o item 1 importa", t.feedback["human_requests"])
        self.assertEqual(len([h for h in t.history if h["step"] == "implement" and h["event"] == "ok"]), 3)

    def test_one_limit_authorization_covers_the_whole_cycle(self):
        # testes sempre falham: implement/test/diagnose chegam juntos ao limite
        self.sb = Sandbox(f"{PY} -c \"import sys; sys.exit(1)\"")
        eng = self.sb.engine()
        asked = self._scripted(eng, ("approve",), ("approve",), ("pause",))
        self.assertEqual(eng.run(), "paused")
        limit_prompts = [a for a in asked if "limite" in a["message"]]
        self.assertEqual(len(limit_prompts), 2)  # 1ª autorização + o pedido da rodada seguinte (pausado)
        t = eng.task
        # a autorização deu uma rodada a mais para TODO o ciclo, sem perguntar etapa por etapa
        self.assertEqual(len([h for h in t.history if h["step"] == "test"]), 4)
        self.assertEqual(len([h for h in t.history if h["step"] == "diagnose"]), 4)

    def test_merge_can_close_without_merging(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        eng = self.sb.engine()
        self._scripted(eng, ("approve",), ("close",))
        self.assertEqual(eng.run(), "done")
        self.assertFalse(eng.task.merged)
        self.assertEqual(git(self.sb.repo, "rev-parse", "--abbrev-ref", "HEAD"), eng.task.branch)  # branch preservada

    def test_sensitive_change_adjustment_reruns_developer_without_undoing(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"", protected=["original/**"], write_target="original/data.bin")
        eng = self.sb.engine()
        self._scripted(eng, ("approve",), ("reject", "usar outra pasta"), ("approve",), ("pause",))
        self.assertEqual(eng.run(), "paused")
        t = eng.task
        self.assertEqual(t.current_step, "merge")
        self.assertEqual(len([h for h in t.history if h["step"] == "implement"]), 2)
        self.assertIn("usar outra pasta", t.feedback["human_requests"])
        self.assertEqual(t.last_failure, "")  # consumido pelo executor na rodada seguinte

    def test_sensitive_pause_resumes_without_rerunning_developer(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"", protected=["original/**"], write_target="original/data.bin")
        eng = self.sb.engine()
        self._scripted(eng, ("approve",), ("pause",))
        self.assertEqual(eng.run(), "paused")
        self.assertEqual(eng.task.current_step, "implement")
        artifact = eng.task.dir / "implementation.md"
        artifact.write_text("MARCADOR: relatório da rodada pausada", encoding="utf-8")
        eng2 = self.sb.engine(task=Task.load(eng.task.dir))
        self._scripted(eng2, ("approve",), ("pause",))
        self.assertEqual(eng2.run(), "paused")
        self.assertEqual(eng2.task.current_step, "merge")
        self.assertIn("MARCADOR", artifact.read_text(encoding="utf-8"))  # o executor não rodou de novo
        self.assertNotIn("_pending_after_write", eng2.task.feedback)

    def test_approve_critical_approves_critical_decisions_without_asking(self):
        console = Console(interactive=False, quiet_stream=True, approve_critical=True)
        self.assertEqual(console.ask_approval("Incorporar?", critical=True).action, "approve")
        plain = Console(interactive=False, auto_approve=True, quiet_stream=True)
        self.assertEqual(plain.ask_approval("Incorporar?", critical=True).action, "pause")

    def test_project_reads_auto_approved_deletions(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        pfile = self.sb.root / "projects" / "Demo" / "project.yaml"
        data = json.loads(pfile.read_text(encoding="utf-8"))
        data["auto_approve_deletions"] = ["Assets/Art/*"]
        pfile.write_text(json.dumps(data), encoding="utf-8")
        project = cfgmod.load_project("Demo", self.sb.root)
        self.assertEqual(project.auto_approve_deletions, ["Assets/Art/*"])

    def test_worktree_keeps_main_repo_on_base_branch_and_merges_there(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        pfile = self.sb.root / "projects" / "Demo" / "project.yaml"
        data = json.loads(pfile.read_text(encoding="utf-8"))
        data["worktrees_dir"] = str(self.sb.tmp / "tarefas")
        pfile.write_text(json.dumps(data), encoding="utf-8")
        (self.sb.repo / "rascunho.txt").write_text("trabalho do desenvolvedor\n", encoding="utf-8")
        eng = self.sb.engine()
        seen = []
        Decision = __import__("orchestrator.ui", fromlist=["Decision"]).Decision

        def ask(message, critical=False, files=None, allow_close=False, labels=None):
            seen.append(git(self.sb.repo, "rev-parse", "--abbrev-ref", "HEAD"))
            if "Incorporar" in message:
                worktree = Path(eng.task.worktree)
                self.assertTrue((worktree / "MOCK_CHANGE.md").exists())
                self.assertFalse((self.sb.repo / "MOCK_CHANGE.md").exists())
            return Decision("approve")

        eng.console = Console(interactive=True, quiet_stream=True)
        eng.console.ask_approval = ask
        self.assertEqual(eng.run(), "done")
        self.assertTrue(eng.task.merged)
        self.assertTrue(all(branch == "main" for branch in seen))  # o repositório principal nunca trocou de branch
        self.assertTrue((self.sb.repo / "MOCK_CHANGE.md").exists())  # incorporado no main
        self.assertEqual(eng.task.worktree, "")
        self.assertFalse((self.sb.tmp / "tarefas" / eng.task.id).exists())
        self.assertNotIn(eng.task.branch, git(self.sb.repo, "branch", "--list"))  # branch integrada apagada
        self.assertEqual((self.sb.repo / "rascunho.txt").read_text(encoding="utf-8"), "trabalho do desenvolvedor\n")

    def test_merge_require_up_to_date_reintegrates_when_base_moved(self):
        """Tarefas paralelas: se o main andou depois da integração, o merge volta para a etapa de
        integração em vez de incorporar algo que não foi validado junto com o main atual."""
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        pfile = self.sb.root / "projects" / "Demo" / "project.yaml"
        data = json.loads(pfile.read_text(encoding="utf-8"))
        data["worktrees_dir"] = str(self.sb.tmp / "tarefas")
        pfile.write_text(json.dumps(data), encoding="utf-8")
        wf = {"name": "par", "description": "teste", "steps": [
            {"id": "branch", "type": "git_branch"},
            {"id": "build", "type": "agent", "role": "developer", "output": "implementation.md",
             "prompt": "{{task.request}}"},
            {"id": "integrate", "type": "command", "output": "integrate.md", "max_visits": 5,
             "command": "git merge --no-edit {{git.base}}"},
            {"id": "merge", "type": "merge", "on_revise": "build", "require_up_to_date": "integrate"},
        ]}
        (self.sb.root / "workflows" / "par.yaml").write_text(json.dumps(wf), encoding="utf-8")
        eng = self.sb.engine(workflow="par")
        Decision = __import__("orchestrator.ui", fromlist=["Decision"]).Decision
        moved = []

        def ask(message, critical=False, files=None, allow_close=False, labels=None):
            if "Incorporar" in message and not moved:  # outra tarefa incorpora no main antes desta
                (self.sb.repo / "OUTRA.md").write_text("outra tarefa\n", encoding="utf-8")
                git(self.sb.repo, "add", "OUTRA.md")
                git(self.sb.repo, "commit", "-q", "-m", "outra")
                moved.append(True)
            return Decision("approve")

        eng.console = Console(interactive=True, quiet_stream=True)
        eng.console.ask_approval = ask
        self.assertEqual(eng.run(), "done")
        self.assertTrue(eng.task.merged)
        self.assertEqual(eng.task.visits.get("integrate"), 2)  # integrou de novo depois que o main andou
        self.assertTrue((self.sb.repo / "OUTRA.md").exists())
        self.assertTrue((self.sb.repo / "MOCK_CHANGE.md").exists())

    def test_skip_unless_file_skips_step_without_work(self):
        """Etapa com skip_unless_file só roda se o arquivo existe e não está vazio."""
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        steps = [
            {"id": "branch", "type": "git_branch"},
            {"id": "lista", "type": "command", "output": "lista.md", "command": "{{task.params.cmd}}"},
            {"id": "polir", "type": "agent", "role": "developer", "output": "polir.md",
             "prompt": "{{task.request}}", "skip_unless_file": "local-data/lista.tsv"},
            {"id": "report", "type": "report", "output": "report.md"},
        ]
        wf = {"name": "pular", "description": "teste", "steps": steps}
        (self.sb.root / "workflows" / "pular.yaml").write_text(json.dumps(wf), encoding="utf-8")
        cases = {
            "vazio": f"{PY} -c \"import os; os.makedirs('local-data', exist_ok=True); open('local-data/lista.tsv','w').close()\"",
            "cheio": f"{PY} -c \"import os; os.makedirs('local-data', exist_ok=True); open('local-data/lista.tsv','w').write('F\\t10\\n')\"",
        }
        for kind, cmd in cases.items():
            project = cfgmod.load_project("Demo", self.sb.root)
            task = Task.create(project.tasks_dir, "Demo", "pular", f"Teste {kind}")
            task.params = {"cmd": cmd}
            task.save()
            eng = self.sb.engine(workflow="pular", task=task)
            self.assertEqual(eng.run(), "done", kind)
            self.assertEqual("polir" in eng.task.artifacts, kind == "cheio", kind)
            git(self.sb.repo, "checkout", "-q", "main")
            git(self.sb.repo, "clean", "-fdq")

    def _engine_paused_at_merge(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        eng = self.sb.engine()
        self.assertEqual(eng.run(), "paused")
        self.assertEqual(eng.task.current_step, "merge")
        approve = __import__("orchestrator.ui", fromlist=["Decision"]).Decision("approve")
        eng2 = self.sb.engine(task=Task.load(eng.task.dir))
        eng2.console = Console(interactive=True, quiet_stream=True)
        eng2.console.ask_approval = lambda *a, **k: approve
        return eng2

    def test_merge_commits_unity_generated_meta_files(self):
        eng = self._engine_paused_at_merge()
        (self.sb.repo / "MOCK_CHANGE.md.meta").write_text("fileFormatVersion: 2\n", encoding="utf-8")
        self.assertEqual(eng.run(), "done")
        self.assertTrue(eng.task.merged)
        self.assertEqual(git(self.sb.repo, "status", "--porcelain"), "")
        self.assertIn("MOCK_CHANGE.md.meta", git(self.sb.repo, "ls-files"))

    def test_merge_pauses_and_lists_foreign_changes(self):
        eng = self._engine_paused_at_merge()
        (self.sb.repo / "rascunho.txt").write_text("meu trabalho\n", encoding="utf-8")
        self.assertEqual(eng.run(), "paused")
        self.assertFalse(eng.task.merged)
        self.assertIn("rascunho.txt", eng.task.pause_reason)
        self.assertNotIn("rascunho.txt", git(self.sb.repo, "ls-files"))  # não commitou trabalho alheio

    def test_task_locked_by_another_live_process_is_not_run(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        eng = self.sb.engine()
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            (eng.task.dir / ".lock").write_text(json.dumps({"pid": other.pid}), encoding="utf-8")
            self.assertEqual(eng.task.lock_owner(), other.pid)
            eng.run()
            self.assertNotIn("plan", eng.task.artifacts)  # nada executou
        finally:
            other.kill()
            other.wait()
        # processo morto: a trava antiga é ignorada e a tarefa roda
        self.assertIsNone(eng.task.lock_owner())
        self.assertEqual(eng.run(), "paused")
        self.assertIn("plan", eng.task.artifacts)
        self.assertFalse((eng.task.dir / ".lock").exists())  # liberada ao final

    def test_dry_run_without_repo(self):
        self.sb = Sandbox("")
        cfg = cfgmod.load_config(self.sb.root)
        project = cfgmod.load_project("Demo", self.sb.root)
        project.repo = None
        wf = cfgmod.load_workflow("reverse_engineering", self.sb.root)
        task = Task.create(project.tasks_dir, "Demo", "reverse_engineering", "Extrair texturas", dry_run=True)
        project.test_command = "pytest"
        eng = Engine(cfg, project, wf, task, Console(interactive=False, auto_approve=True, quiet_stream=True))
        self.assertEqual(eng.run(), "done")
        self.assertIn("output_analysis", task.artifacts)


class ClaudeBackendTests(unittest.TestCase):
    """Limite de uso e falha de rede: espera/nova tentativa continuando a mesma sessão."""

    def make(self, results, **cfg):
        from orchestrator.integrations.claude import ClaudeBackend
        from datetime import datetime
        b = ClaudeBackend("claude", {"command": ["claude", "-p"], "model": "sonnet", "reasoning_effort": "minimal", **cfg},
                          Console(interactive=False, quiet_stream=True), "reviewer")
        b.calls, b.slept = [], []
        b.sleep = b.slept.append
        b.now = lambda: datetime(2026, 11, 19, 13, 0)
        queue = list(results)

        def fake_exec(cmd, prompt, cwd, timeout, merge_stderr=True, env=None):
            b.calls.append((cmd, prompt))
            b.envs = getattr(b, 'envs', []) + [env]
            rc, out, err = queue.pop(0)
            b.last_stderr = err
            return rc, out
        b.exec = fake_exec
        return b

    def req(self):
        from orchestrator.integrations import RunRequest
        return RunRequest(prompt="PLANO", cwd=ROOT, mode="read_only", task_dir=ROOT, step_id="s", role="reviewer")

    def test_parse_reset_time(self):
        from datetime import datetime
        from orchestrator.integrations.claude import parse_reset_time
        now = datetime(2026, 11, 19, 13, 0)
        self.assertEqual(parse_reset_time("2:10pm (America/Sao_Paulo)", now), datetime(2026, 11, 19, 14, 10))
        self.assertEqual(parse_reset_time("12:20am", now), datetime(2026, 11, 20, 0, 20))
        self.assertEqual(parse_reset_time("Nov 20, 12pm", now), datetime(2026, 11, 20, 12, 0))
        self.assertIsNone(parse_reset_time("logo mais", now))

    def test_model_and_effort_args(self):
        b = self.make([(0, "ok", "")])
        self.assertEqual(b.run(self.req()), "ok")
        cmd, prompt = b.calls[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "low")
        self.assertIn("--session-id", cmd)
        self.assertEqual(prompt, "PLANO")

    def test_waits_for_short_limit_and_resumes_session(self):
        b = self.make([(1, "You've hit your 5-hour limit · resets 2:10pm (America/Sao_Paulo)", ""), (0, "plano final", "")])
        self.assertEqual(b.run(self.req()), "plano final")
        self.assertAlmostEqual(b.slept[0], 70 * 60 + 120)
        first, second = b.calls[0][0], b.calls[1][0]
        session = first[first.index("--session-id") + 1]
        self.assertEqual(second[second.index("--resume") + 1], session)
        self.assertNotEqual(b.calls[1][1], "PLANO")

    def test_weekly_limit_pauses_with_cause(self):
        from orchestrator.integrations import BackendError
        b = self.make([(1, "You've hit your weekly limit · resets Nov 22, 12pm (America/Sao_Paulo)",
                        "Denying Bash also turns off the PowerShell tool, so Claude has neither.")])
        with self.assertRaises(BackendError) as ctx:
            b.run(self.req())
        msg = str(ctx.exception)
        self.assertIn("limite de uso da conta Claude (weekly)", msg)
        self.assertNotIn("PowerShell", msg)
        self.assertEqual(b.slept, [])

    def test_network_retries_then_gives_up_with_cause(self):
        from orchestrator.integrations import BackendError
        err = "API Error: Can't reach the API server (ENOTFOUND)"
        b = self.make([(1, "", err)] * 3, network_retries=2, network_retry_wait=10)
        with self.assertRaises(BackendError) as ctx:
            b.run(self.req())
        self.assertIn("sem conexão", str(ctx.exception))
        self.assertEqual(b.slept, [10, 20])
        self.assertIn("--resume", b.calls[1][0])

    def test_resume_not_found_restarts_fresh(self):
        b = self.make([(1, "", "ENOTFOUND"), (1, "", "No conversation found with session ID x"), (0, "ok", "")])
        self.assertEqual(b.run(self.req()), "ok")
        self.assertIn("--session-id", b.calls[2][0])
        self.assertEqual(b.calls[2][1], "PLANO")


class AgentEnvTests(unittest.TestCase):
    def test_agent_cli_receives_main_repo_path(self):
        from orchestrator.agents.base import Agent
        from orchestrator.integrations.base import Backend

        seen = {}

        class FakeBackend(Backend):
            def run(self, req):
                seen.update(req.env)
                return "ok"

        sb = Sandbox(f"{PY} -c \"print('ok')\"")
        try:
            project = cfgmod.load_project("Demo", sb.root)
            console = Console(interactive=False, quiet_stream=True)
            agent = Agent.__new__(Agent)
            agent.backend = FakeBackend("fake", {}, console, "developer")
            agent.console, agent.role, agent.title, agent.default_mode = console, "developer", "Dev", "write"
            agent.limits = {}
            agent.build_prompt = lambda prompt, project: prompt
            agent._guard = lambda text: None
            agent.run("x", cwd=sb.tmp, task_dir=sb.tmp, step_id="s", project=project)
            self.assertEqual(seen.get("ORQ_MAIN_REPO"), str(project.repo))
        finally:
            shutil.rmtree(sb.tmp, ignore_errors=True)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        pfile = self.sb.root / "projects" / "Demo" / "project.yaml"
        data = json.loads(pfile.read_text(encoding="utf-8"))
        data["worktrees_dir"] = str(self.sb.tmp / "tarefas")
        pfile.write_text(json.dumps(data), encoding="utf-8")
        self.project = cfgmod.load_project("Demo", self.sb.root)

    def tearDown(self):
        shutil.rmtree(self.sb.tmp, ignore_errors=True)

    def _task(self, status, branch="", merged=True, worktree=False, dirty=False):
        repo = self.sb.repo
        t = Task.create(self.project.tasks_dir, "Demo", "feature_development", f"tarefa {status} {branch}")
        if branch:
            path = self.sb.tmp / "tarefas" / t.id
            git(repo, "worktree", "add", "-q", "-b", branch, str(path), "main")
            (path / f"{branch.replace('/', '_')}.txt").write_text("x\n", encoding="utf-8")
            git(path, "add", "-A")
            git(path, "commit", "-q", "-m", branch)
            if merged:
                git(repo, "merge", "-q", "--no-ff", "-m", f"merge {branch}", branch)
            if dirty:
                (path / "pendente.txt").write_text("nao commitado\n", encoding="utf-8")
            if worktree:
                t.worktree = str(path)
            else:
                git(repo, "worktree", "remove", "--force", str(path))
            t.branch = branch
        t.status = status
        t.save()
        return t

    def test_preview_deletes_nothing_and_confirm_cleans_only_finished_work(self):
        from orchestrator import cleanup

        done = self._task("done", "feature/a", worktree=True)
        done_nowt = self._task("done", "feature/b")
        unmerged = self._task("cancelled", "feature/c", merged=False)
        dirty = self._task("done", "feature/d", worktree=True, dirty=True)
        paused = self._task("paused", "feature/e", worktree=True, merged=True)
        loose = self.project.tasks_dir / "_log-x.txt"
        loose.write_text("log\n", encoding="utf-8")
        bdir = self.project.dir / "batches"
        bdir.mkdir()
        (bdir / "l1.json").write_text(json.dumps({"id": "l1", "tasks": [done.id, paused.id]}), encoding="utf-8")
        (bdir / "l2.json").write_text(json.dumps({"id": "l2", "tasks": [done_nowt.id]}), encoding="utf-8")

        plan = cleanup.plan_cleanup(self.project)
        self.assertEqual({t.id for t in plan.tasks}, {done.id, done_nowt.id, unmerged.id})
        self.assertEqual(sorted(plan.branches), ["feature/a", "feature/b"])
        self.assertTrue(done.dir.exists() and loose.exists())  # só planejou

        self.assertEqual(cleanup.apply_cleanup(self.project, plan, log=lambda *_: None), 0)
        for t in (done, done_nowt, unmerged):
            self.assertFalse(t.dir.exists())
        for t in (dirty, paused):
            self.assertTrue(t.dir.exists())
            self.assertTrue(Path(t.worktree).exists())
        self.assertFalse(Path(done.worktree).exists())
        self.assertFalse(loose.exists())
        branches = git(self.sb.repo, "branch", "--list")
        self.assertNotIn("feature/a", branches)
        self.assertNotIn("feature/b", branches)
        for kept in ("feature/c", "feature/d", "feature/e"):
            self.assertIn(kept, branches)  # não integrada, worktree suja, tarefa pausada
        self.assertEqual(json.loads((bdir / "l1.json").read_text(encoding="utf-8"))["tasks"], [paused.id])
        self.assertFalse((bdir / "l2.json").exists())

    def test_cli_preview_and_before_filter(self):
        from orchestrator.main import main as cli

        t = self._task("done", "feature/z")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli(["--root", str(self.sb.root), "limpar", "-p", "Demo"])
        self.assertIn("1 tarefa(s)", out.getvalue())
        self.assertTrue(t.dir.exists())
        with contextlib.redirect_stdout(io.StringIO()):
            cli(["--root", str(self.sb.root), "limpar", "-p", "Demo", "--confirmar", "--antes-de", "2000-01-01"])
        self.assertTrue(t.dir.exists())  # mais nova que a data: fica
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli(["--root", str(self.sb.root), "limpar", "-p", "Demo", "--confirmar"]), 0)
        self.assertFalse(t.dir.exists())
        self.assertNotIn("feature/z", git(self.sb.repo, "branch", "--list"))


if __name__ == "__main__":
    unittest.main()
