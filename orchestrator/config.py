"""Carrega configuração global, projetos e workflows."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path

try:  # PyYAML é opcional: sem ele usamos o leitor mínimo embutido
    import yaml as _yaml
except ImportError:  # pragma: no cover
    _yaml = None

from . import miniyaml

ROOT = Path(__file__).resolve().parent.parent

STEP_TYPES = {"agent", "approval", "command", "git_branch", "report", "merge",
              # Análise de funções (orchestrator/function_analysis.py): aditivos, opcionais.
              "extract_json", "verify", "analysis_report"}
ROLES = {"planner", "developer", "reviewer", "local", "analyst"}
# Etapas que escrevem no repositório: proibidas em workflows "access: read_only".
WRITE_STEP_TYPES = {"git_branch", "merge"}


class ConfigError(Exception):
    pass


def load_yaml(path: Path) -> dict:
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = _yaml.safe_load(text) if _yaml else miniyaml.loads(text)
    except Exception as exc:
        raise ConfigError(f"{path}: YAML inválido ({exc})") from exc
    return data or {}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


DEFAULTS = {
    "agents": {
        "planner": {"backend": "claude", "fallback": "manual"},
        "developer": {"backend": "codex", "fallback": "manual"},
        "reviewer": {"backend": "claude", "fallback": "manual"},
        "local": {"backend": "ollama", "fallback": "manual"},
        # Analista de funções (workflows ps2_function_*). Somente leitura.
        "analyst": {"backend": "claude", "fallback": "manual"},
    },
    "backends": {},
    "engine": {
        "max_visits_per_step": 3,
        "review_rounds_before_human": 2,
        "max_artifact_chars": 30000,
        "max_diff_chars": 40000,
        "command_timeout": 1800,
        # Máximo de chamadas simultâneas por backend (ex.: {claude: 2, codex: 1}). Vazio = sem limite.
        # Só tem efeito quando há tarefas em paralelo.
        "max_concurrent_per_backend": {},
    },
    "safety": {"require_distinct_reviewer": True, "sensitive_data_guard": {"enabled": False, "patterns": []}},
}


def load_config(root: Path = ROOT) -> dict:
    path = Path(root) / "config.yaml"
    cfg = _deep_merge(DEFAULTS, load_yaml(path) if path.exists() else {})
    validate_config(cfg)
    return cfg


def validate_config(cfg: dict) -> None:
    for role in ROLES:
        if role not in cfg["agents"] or "backend" not in cfg["agents"][role]:
            raise ConfigError(f"config.yaml: papel '{role}' sem backend configurado")
    if cfg["safety"].get("require_distinct_reviewer"):
        dev = cfg["agents"]["developer"]["backend"]
        rev = cfg["agents"]["reviewer"]["backend"]
        if dev == rev and dev not in ("manual", "mock"):
            raise ConfigError(
                f"config.yaml: reviewer e developer usam o mesmo backend ('{dev}'). "
                "O revisor não pode aprovar as próprias alterações."
            )


# ---------------------------------------------------------------- projetos
@dataclass
class Project:
    name: str
    dir: Path
    repo: Path | None
    description: str = ""
    base_branch: str = "main"
    delete_merged_branches: bool = True
    branch_prefix: str = "feature/"
    test_command: str = ""
    auto_commit: bool = True
    protected_paths: list = field(default_factory=list)
    # Exclusões nestes caminhos não pedem autorização (ex.: arquivos gerados pela Unity).
    auto_approve_deletions: list = field(default_factory=list)
    # Pasta onde cada tarefa ganha uma cópia de trabalho própria (git worktree). Vazio = desligado:
    # a tarefa troca de branch no próprio repositório.
    worktrees_dir: str = ""
    docs: list = field(default_factory=list)
    instructions: str = ""
    # Seção "config:" do project.yaml: sobrescreve a configuração global só neste projeto
    # (ex.: agents.developer.reasoning_effort, engine.max_visits_per_step).
    overrides: dict = field(default_factory=dict)
    # ---- campos opcionais da análise de funções / paralelismo (padrões = comportamento antigo)
    # Variáveis livres usadas nos templates como {{project.vars.nome}} (ex.: caminho do ELF de referência).
    vars: dict = field(default_factory=dict)
    # Verificadores determinísticos (montar, linkar, comparar bytes...). Veja docs/FUNCOES_PS2.md.
    verification: dict = field(default_factory=dict)
    # Paralelismo: {max_tasks: N}. Padrão 1 = uma tarefa por vez no projeto (como antes).
    parallel: dict = field(default_factory=dict)
    # Arquivos que nenhum agente pode alterar, mesmo ignorados pelo git (globs relativos ao repo ou absolutos).
    # Conferidos antes/depois de cada etapa de agente em workflows somente leitura.
    read_only_paths: list = field(default_factory=list)
    # Regras para o contexto anexado aos prompts na importação de funções.
    context: dict = field(default_factory=dict)

    @property
    def max_parallel_tasks(self) -> int:
        try:
            return max(1, int((self.parallel or {}).get("max_tasks", 1)))
        except (TypeError, ValueError):
            return 1

    @property
    def tasks_dir(self) -> Path:
        return self.dir / "tasks"

    @property
    def has_repo(self) -> bool:
        return bool(self.repo) and self.repo.is_dir()


def list_projects(root: Path = ROOT) -> list[str]:
    pdir = Path(root) / "projects"
    if not pdir.is_dir():
        return []
    return sorted(p.name for p in pdir.iterdir() if (p / "project.yaml").exists() and not p.name.startswith("_"))


def load_project(name: str, root: Path = ROOT) -> Project:
    pdir = Path(root) / "projects" / name
    pfile = pdir / "project.yaml"
    if not pfile.exists():
        raise ConfigError(f"Projeto '{name}' não encontrado em {pdir}")
    data = load_yaml(pfile)
    repo_raw = (data.get("repo") or "").strip()
    repo = None
    if repo_raw:
        repo = Path(repo_raw)
        if not repo.is_absolute():
            repo = (pdir / repo).resolve()
    instr_file = pdir / "INSTRUCTIONS.md"
    return Project(
        name=data.get("name", name),
        dir=pdir,
        repo=repo,
        description=data.get("description", ""),
        base_branch=data.get("base_branch", "main"),
        delete_merged_branches=bool(data.get("delete_merged_branches", True)),
        branch_prefix=data.get("branch_prefix", "feature/"),
        test_command=data.get("test_command") or "",
        auto_commit=bool(data.get("auto_commit", True)),
        protected_paths=list(data.get("protected_paths") or []),
        auto_approve_deletions=list(data.get("auto_approve_deletions") or []),
        worktrees_dir=str(data.get("worktrees_dir") or ""),
        docs=list(data.get("docs") or []),
        instructions=instr_file.read_text(encoding="utf-8") if instr_file.exists() else "",
        overrides=dict(data.get("config") or {}),
        vars=dict(data.get("vars") or {}),
        verification=dict(data.get("verification") or {}),
        parallel=dict(data.get("parallel") or {}),
        read_only_paths=list(data.get("read_only_paths") or []),
        context=dict(data.get("context") or {}),
    )


OVERRIDABLE = {"agents", "backends", "engine", "safety"}


def config_for_project(cfg: dict, project: Project) -> dict:
    """Configuração efetiva de um projeto: global + seção config: do project.yaml."""
    unknown = set(project.overrides) - OVERRIDABLE
    if unknown:
        raise ConfigError(
            f"{project.dir / 'project.yaml'}: seção config com chaves desconhecidas {sorted(unknown)} "
            f"(permitidas: {sorted(OVERRIDABLE)})"
        )
    merged = _deep_merge(cfg, project.overrides)
    validate_config(merged)
    return merged


# ------------------------------------------------------------ projeto atual
def _settings_path(root: Path) -> Path:
    return Path(root) / "settings.local.json"


def get_current_project(root: Path = ROOT) -> str | None:
    """Projeto em que você está trabalhando (escolhido na interface ou com 'main.py projeto')."""
    try:
        import json

        name = json.loads(_settings_path(root).read_text(encoding="utf-8")).get("current_project")
    except (OSError, ValueError):
        return None
    return name if name in list_projects(root) else None


def set_current_project(name: str | None, root: Path = ROOT) -> None:
    import json

    if name is not None and name not in list_projects(root):
        raise ConfigError(f"Projeto '{name}' não existe. Projetos: {', '.join(list_projects(root))}")
    path = _settings_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data["current_project"] = name
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


# --------------------------------------------------------------- workflows
def _workflow_dirs(root: Path) -> list[Path]:
    """Pastas de workflows: a global (workflows/) e a de cada projeto (projects/*/workflows/).
    Workflows de projeto podem ficar num repositório privado próprio do projeto (projetos são ignorados
    pelo git principal). Se o mesmo nome existir nas duas, vale o global."""
    root = Path(root)
    dirs = [root / "workflows"]
    pdir = root / "projects"
    if pdir.is_dir():
        dirs += sorted(d / "workflows" for d in pdir.iterdir() if d.is_dir())
    return [d for d in dirs if d.is_dir()]


def list_workflows(root: Path = ROOT) -> list[str]:
    return sorted({p.stem for d in _workflow_dirs(root) for p in d.glob("*.yaml")})


def load_workflow(name: str, root: Path = ROOT) -> dict:
    path = next((d / f"{name}.yaml" for d in _workflow_dirs(root) if (d / f"{name}.yaml").exists()), None)
    if path is None:
        raise ConfigError(f"Workflow '{name}' não encontrado em {Path(root) / 'workflows'} nem em projects/*/workflows")
    wf = load_yaml(path)
    wf.setdefault("name", name)
    validate_workflow(wf)
    return wf


def validate_workflow(wf: dict) -> None:
    steps = wf.get("steps") or []
    if not steps:
        raise ConfigError(f"Workflow '{wf['name']}' não tem etapas")
    ids = [s.get("id") for s in steps]
    if len(set(ids)) != len(ids) or None in ids:
        raise ConfigError(f"Workflow '{wf['name']}': ids de etapa ausentes ou duplicados")
    valid_targets = set(ids) | {"end"}
    access = wf.get("access", "write")
    if access not in ("write", "read_only"):
        raise ConfigError(f"Workflow '{wf['name']}': access inválido '{access}' (use write ou read_only)")
    for s in steps:
        if s.get("type") not in STEP_TYPES:
            raise ConfigError(f"Etapa '{s['id']}': tipo inválido '{s.get('type')}' (use {sorted(STEP_TYPES)})")
        if s["type"] == "agent" and s.get("role") not in ROLES:
            raise ConfigError(f"Etapa '{s['id']}': papel inválido '{s.get('role')}' (use {sorted(ROLES)})")
        if access == "read_only":
            if s["type"] in WRITE_STEP_TYPES:
                raise ConfigError(f"Workflow '{wf['name']}' é somente leitura: etapa '{s['id']}' ({s['type']}) não é permitida")
            if s.get("mode") == "write":
                raise ConfigError(f"Workflow '{wf['name']}' é somente leitura: etapa '{s['id']}' não pode usar mode: write")
        for key in ("next", "on_fail", "on_reject"):
            if s.get(key) and s[key] not in valid_targets:
                raise ConfigError(f"Etapa '{s['id']}': {key} aponta para etapa inexistente '{s[key]}'")
