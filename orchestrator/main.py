"""Linha de comando do AI Development Orchestrator.

    python main.py                         modo interativo
    python main.py run -p JLH-DE -w feature_development "tarefa..."
    python main.py resume <task_id|last>
    python main.py list [-p PROJETO]
    python main.py status <task_id|last>
    python main.py doctor
    python main.py new-project NOME --repo CAMINHO [--test "pytest -q"]
    python main.py funcoes importar LISTA.tsv [-p PROJ] [--grupo N] [--listagem disasm.txt]
    python main.py funcoes adicionar NOME --inicio 0x... --fim 0x... [-p PROJ]
    python main.py lote run [ID|last] [--paralelo N]   /   lote status [ID|last]   /   lote list
    python main.py pause ID   /   python main.py cancel ID
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from . import config as cfgmod
from .config import ROOT, ConfigError
from .integrations import BackendError, make_backend
from .state import Task
from .ui import Console
from .workflow import Engine


# ------------------------------------------------------------------ helpers
def all_tasks(root: Path, project: str | None = None) -> list[Task]:
    tasks = []
    for state in (Path(root) / "projects").glob(f"{project or '*'}/tasks/*/state.json"):
        try:
            tasks.append(Task.load(state.parent))
        except Exception:
            continue
    return sorted(tasks, key=lambda t: t.created_at)


def find_task(root: Path, ref: str, project: str | None = None) -> Task:
    """Busca por id (em qualquer projeto). 'last' = última tarefa do projeto atual (ou de todos)."""
    tasks = all_tasks(root)
    if not tasks:
        raise ConfigError("Nenhuma tarefa encontrada.")
    if ref == "last":
        scoped = [t for t in tasks if not project or t.project == project]
        if not scoped:
            raise ConfigError(f"Nenhuma tarefa no projeto {project}.")
        return scoped[-1]
    matches = [t for t in tasks if t.id == ref] or [t for t in tasks if t.id.startswith(ref)]
    if len(matches) != 1:
        raise ConfigError(f"Tarefa '{ref}' {'ambígua' if matches else 'não encontrada'}.")
    return matches[0]


def run_task(root: Path, task: Task, console: Console) -> str:
    project = cfgmod.load_project(task.project, root)
    cfg = cfgmod.config_for_project(cfgmod.load_config(root), project)
    workflow = cfgmod.load_workflow(task.workflow, root)
    console.header(f"{project.name} / {workflow['name']} / {task.id}")
    console.info(f"pasta da tarefa: {task.dir}")
    return Engine(cfg, project, workflow, task, console).run()


def resolve_project(name: str | None, root: Path) -> str:
    """Projeto explícito (-p) ou o projeto atual; erro claro se nenhum."""
    if name:
        cfgmod.load_project(name, root)  # valida
        return name
    current = cfgmod.get_current_project(root)
    if not current:
        raise ConfigError(
            "Nenhum projeto selecionado. Use -p PROJETO ou escolha o projeto atual com: "
            "python main.py projeto NOME  (projetos: " + ", ".join(cfgmod.list_projects(root)) + ")"
        )
    return current


def new_task(root: Path, project_name: str, workflow: str, request: str, dry_run: bool,
             account: str | None = None) -> Task:
    project = cfgmod.load_project(project_name, root)
    cfgmod.load_workflow(workflow, root)  # valida antes de criar
    if not request.strip():
        raise ConfigError("A descrição da tarefa está vazia.")
    params = {}
    if account:
        # Conta Claude da tarefa: vale para todos os papéis do config.yaml (o que não usa o Claude ignora).
        cfg = cfgmod.load_config(root)
        accounts = ((cfg.get("backends") or {}).get("claude") or {}).get("accounts") or {}
        if account not in accounts:
            raise ConfigError(f"conta Claude '{account}' não está em backends.claude.accounts "
                              f"(contas: {', '.join(accounts) or 'nenhuma'})")
        params["agents"] = {role: {"account": account} for role in (cfg.get("agents") or {})}
    return Task.create(project.tasks_dir, project_name, workflow, request, dry_run=dry_run, params=params)


# ----------------------------------------------------------------- comandos
def cmd_interactive(args, root: Path) -> int:
    console = Console(interactive=True, auto_approve=args.auto_approve)
    console.header("AI Development Orchestrator")
    projects = cfgmod.list_projects(root)
    if not projects:
        console.error("Nenhum projeto. Crie um com: python main.py new-project NOME --repo CAMINHO")
        return 1
    project = cfgmod.get_current_project(root)
    if project:
        console.info(f"Projeto atual: {project}  (para trocar: python main.py projeto NOME)")
    else:
        project = projects[console.choose("Projeto:", projects)]
        cfgmod.set_current_project(project, root)
    paused = [t for t in all_tasks(root, project) if t.status in ("paused", "running")]
    if paused:
        opts = [f"{t.id} em '{t.current_step}'" for t in paused] + ["Nova tarefa"]
        idx = console.choose(f"Há tarefas pausadas em {project}. Retomar alguma?", opts)
        if idx < len(paused):
            return 0 if run_task(root, paused[idx], console) in ("done", "paused") else 1
    workflows = cfgmod.list_workflows(root)
    workflow = workflows[console.choose("Workflow:", workflows)]
    request = console.ask_multiline("Tarefa:")
    task = new_task(root, project, workflow, request, args.dry_run)
    return 0 if run_task(root, task, console) in ("done", "paused") else 1


def cmd_run(args, root: Path) -> int:
    console = Console(interactive=not args.non_interactive, auto_approve=args.auto_approve,
                      approve_critical=getattr(args, "approve_critical", False))
    request = args.task
    if args.file:
        request = Path(args.file).read_text(encoding="utf-8")
    if not request:
        request = console.ask_multiline("Tarefa:")
    task = new_task(root, resolve_project(args.project, root), args.workflow, request, args.dry_run,
                    getattr(args, "account", None))
    if getattr(args, "branch", None):
        # Continua numa branch existente (ou cria com esse nome): a etapa git_branch usa task.branch.
        task.branch = args.branch
        task.save()
    return 0 if run_task(root, task, console) in ("done", "paused") else 1


def cmd_resume(args, root: Path) -> int:
    console = Console(interactive=not args.non_interactive, auto_approve=args.auto_approve,
                      approve_critical=getattr(args, "approve_critical", False))
    task = find_task(root, args.task_id, cfgmod.get_current_project(root))
    if args.from_step:
        task.current_step = args.from_step
    return 0 if run_task(root, task, console) in ("done", "paused") else 1


def cmd_list(args, root: Path) -> int:
    project = None if args.todos else (args.project or cfgmod.get_current_project(root))
    print(f"Projeto: {project or 'todos'}")
    tasks = all_tasks(root, project)
    if not tasks:
        print("Nenhuma tarefa.")
    for t in tasks:
        print(f"{t.status:<10} {t.project:<12} {t.workflow:<22} {t.current_step or '-':<16} {t.id}")
    return 0


def cmd_project(args, root: Path) -> int:
    if args.none:
        cfgmod.set_current_project(None, root)
        print("Nenhum projeto atual: comandos e interface mostram todos os projetos.")
        return 0
    if args.name:
        cfgmod.set_current_project(args.name, root)
    current = cfgmod.get_current_project(root)
    print(f"Projeto atual: {current or '(nenhum)'}\n")
    for name in cfgmod.list_projects(root):
        p = cfgmod.load_project(name, root)
        n = len(all_tasks(root, name))
        mark = "*" if name == current else " "
        print(f" {mark} {name:<16} {n:>3} tarefa(s)  repo: {p.repo or '(não configurado)'}")
    return 0


def cmd_status(args, root: Path) -> int:
    t = find_task(root, args.task_id, cfgmod.get_current_project(root))
    print(f"Tarefa:   {t.id}\nProjeto:  {t.project}\nWorkflow: {t.workflow}\nStatus:   {t.status}")
    print(f"Etapa:    {t.current_step or '-'}\nBranch:   {t.branch or '-'}\nPasta:    {t.dir}")
    print("\nArtefatos:")
    for name, f in t.artifacts.items():
        print(f"  {name:<14} {t.dir / f}")
    print("\nÚltimos eventos:")
    for h in t.history[-8:]:
        print(f"  {h['ts']}  {h['step']:<14} {h['event']:<8} {(h.get('detail') or '')[:80]}")
    return 0


def cmd_doctor(args, root: Path) -> int:
    console = Console()
    cfg = cfgmod.load_config(root)
    console.header("Diagnóstico do ambiente")
    console.info(f"Python {sys.version.split()[0]}")
    console.info(f"git: {shutil.which('git') or 'NÃO ENCONTRADO'}")
    console.info(f"VS Code (code): {shutil.which('code') or 'não encontrado (opcional)'}")
    print()
    for role, rcfg in cfg["agents"].items():
        for kind in ("backend", "fallback"):
            name = rcfg.get(kind)
            if not name:
                continue
            try:
                ok, msg = make_backend(name, cfg, console, role).available()
            except BackendError as exc:
                ok, msg = False, str(exc)
            (console.success if ok else console.warn)(f"{role:<10} {kind:<8} {name:<7} {msg}")
    print()
    for name in cfgmod.list_projects(root):
        p = cfgmod.load_project(name, root)
        state = "ok" if p.has_repo else "repo não configurado"
        console.info(f"projeto {name:<12} {state}  test_command: {p.test_command or '(vazio)'}")
    return 0


def cmd_new_project(args, root: Path) -> int:
    pdir = Path(root) / "projects" / args.name
    if pdir.exists():
        print(f"Projeto já existe: {pdir}")
        return 1
    template = Path(root) / "projects" / "_template"
    shutil.copytree(template, pdir)
    pfile = pdir / "project.yaml"
    text = pfile.read_text(encoding="utf-8")
    text = text.replace("name: NOME_DO_PROJETO", f"name: {args.name}")
    repo = Path(args.repo).resolve().as_posix() if args.repo else ""
    text = text.replace('repo: ""', f'repo: "{repo}"')
    if args.test:
        text = text.replace('test_command: ""', f'test_command: "{args.test}"')
    pfile.write_text(text, encoding="utf-8")
    print(f"Projeto criado em {pdir}. Edite project.yaml e INSTRUCTIONS.md.")
    return 0


# --------------------------------------------------- funções PS2 e lotes
def _agents_from_args(args) -> dict:
    from .function_import import make_agents_param

    return make_agents_param(getattr(args, "analyst", None), getattr(args, "reviewer", None),
                             getattr(args, "account", None))


def cmd_functions_import(args, root: Path) -> int:
    import re as _re

    from . import function_import as fi

    project = cfgmod.load_project(resolve_project(args.project, root), root)
    cfgmod.load_workflow(args.workflow, root)
    end_inclusive = True if args.end_inclusive else (False if args.end_exclusive else None)
    records = fi.load_function_list(Path(args.file), end_inclusive=end_inclusive)
    total = len(records)
    if args.filter:
        rx = _re.compile(args.filter)
        records = [r for r in records if rx.search(r.name)]
    if args.limit:
        records = records[: args.limit]
    print(f"{total} função(ões) válidas em {args.file}; {len(records)} selecionada(s).")
    if args.check:
        for r in records[:50]:
            print(f"  {r.name:<32} 0x{r.entry:08x}  {r.size:>7} bytes  {len(r.ranges)} faixa(s)")
        print("(--check: nenhuma tarefa criada)")
        return 0
    batch_id, tasks = fi.create_function_tasks(
        project, records, workflow=args.workflow, group_size=args.group_size, mode=args.mode,
        agents=_agents_from_args(args), listing=Path(args.listing) if args.listing else None,
        context_dir=Path(args.context_dir) if args.context_dir else None,
        symbols_file=Path(args.symbols) if args.symbols else None, list_dir=Path(args.file).resolve().parent,
        max_chars=args.max_context_chars, dry_run=args.dry_run, source=Path(args.file).stem,
    )
    print(f"Lote {batch_id}: {len(tasks)} tarefa(s) criada(s) em {project.tasks_dir}")
    print(f"Para executar: python main.py lote run {batch_id}            (serial)")
    print(f"           ou: python main.py lote run {batch_id} --paralelo N (paralelo; limite: parallel.max_tasks = "
          f"{project.max_parallel_tasks})")
    return 0


def cmd_functions_chunks(args, root: Path) -> int:
    from . import function_import as fi

    project = cfgmod.load_project(resolve_project(args.project, root), root)
    cfgmod.load_workflow(args.workflow, root)
    merged: dict = {}
    for f in args.files:
        if Path(f).is_file() and not Path(f).read_text(encoding="utf-8", errors="replace").strip():
            print(f"Aviso: {f} está vazio; ignorado.")
            continue
        for r in fi.load_function_list(Path(f), strict=False):
            cur = merged.setdefault(r.entry, r)  # a mesma função pode vir em mais de um arquivo
            if cur is not r:
                cur.ranges = sorted(set(cur.ranges) | set(r.ranges))
    records = sorted(merged.values(), key=lambda r: r.entry)
    start, end = fi.parse_address(args.start, "início"), fi.parse_address(args.end, "fim")
    size = fi.parse_size(args.size) if args.size else 0
    if not args.count and not size:
        raise ConfigError("informe --trechos N ou --tamanho BYTES")
    plan = fi.plan_chunks(records, start, end, count=args.count, size=size)
    print(f"{len(records)} função(ões) lidas; {len(plan)} trecho(s) em 0x{start:08x}..0x{end - 1:08x} "
          "(cortes só fora de funções):")
    for s_, e_, n in plan:
        print(f"  0x{s_:08x}..0x{e_ - 1:08x}  {e_ - s_:>8} bytes  {n:>5} função(ões)")
    if args.check:
        print("(--check: nenhuma tarefa criada)")
        return 0
    batch_id, tasks = fi.create_chunk_tasks(project, records, start=start, end=end, workflow=args.workflow,
                                            count=args.count, size=size, dry_run=args.dry_run,
                                            source=",".join(Path(f).name for f in args.files))
    print(f"Lote {batch_id}: {len(tasks)} tarefa(s).")
    print(f"Para executar em paralelo: python main.py lote run {batch_id} --paralelo {project.max_parallel_tasks}")
    return 0


def cmd_functions_data(args, root: Path) -> int:
    from . import function_import as fi

    project = cfgmod.load_project(resolve_project(args.project, root), root)
    cfgmod.load_workflow(args.workflow, root)
    elf = args.elf or project.vars.get("reference_elf")
    if not elf or not Path(elf).is_file():
        raise ConfigError("informe --elf (ou vars.reference_elf no project.yaml) com o ELF de referência")
    start, end = fi.parse_address(args.start, "início"), fi.parse_address(args.end, "fim")
    size = fi.parse_size(args.size)
    sections = fi.loaded_sections(fi.elf_sections(Path(elf)), start, end)
    if not sections:
        raise ConfigError(f"nenhuma seção carregada com conteúdo em 0x{start:08x}..0x{end - 1:08x}")
    plan = fi.plan_data_chunks(start, end, size, cuts=[x["addr"] for x in sections])
    print(f"Seções em 0x{start:08x}..0x{end - 1:08x}: "
          + ", ".join(f"{x['name']} 0x{x['addr']:08x}+0x{x['size']:x}" for x in sections))
    print(f"{len(plan)} trecho(s) de dados (cortes no início de cada seção):")
    for s_, e_, _ in plan:
        names = [x["name"] for x in sections if x["addr"] < e_ and x["addr"] + x["size"] > s_]
        print(f"  0x{s_:08x}..0x{e_ - 1:08x}  {e_ - s_:>8} bytes  {', '.join(names) or 'padding'}")
    if args.check:
        print("(--check: nenhuma tarefa criada)")
        return 0
    batch_id, tasks = fi.create_chunk_tasks(project, [], start=start, end=end, workflow=args.workflow,
                                            size=size, dry_run=args.dry_run, source=Path(elf).name,
                                            chunk_dir=args.dir, plan=plan, kind="ps2_data_chunk",
                                            sections=sections)
    print(f"Lote {batch_id}: {len(tasks)} tarefa(s).")
    print(f"Para executar em paralelo: python main.py lote run {batch_id} -p {project.name} "
          f"--paralelo {project.max_parallel_tasks}")
    return 0


def cmd_functions_add(args, root: Path) -> int:
    from . import function_import as fi

    project = cfgmod.load_project(resolve_project(args.project, root), root)
    cfgmod.load_workflow(args.workflow, root)
    row = {"name": args.name, "start": args.start, "_origin": "linha de comando", "signature": args.signature or "",
           "notes": args.notes or "", "disassembly_file": args.disasm_file or "",
           "pseudocode_file": args.pseudocode_file or "", "source_file": args.source_file or ""}
    if args.end:
        row["end"] = args.end
    elif args.size:
        row["size"] = args.size
    else:
        raise ConfigError("informe --fim (exclusivo) ou --tamanho")
    errors: list = []
    records = fi._group_rows([row], errors)
    if errors:
        raise fi.FunctionListError("função inválida:\n" + "\n".join(f"  - {e}" for e in errors))
    _, tasks = fi.create_function_tasks(
        project, records, workflow=args.workflow, mode=args.mode, agents=_agents_from_args(args),
        listing=Path(args.listing) if args.listing else None, list_dir=Path.cwd(),
        dry_run=args.dry_run, source=args.name, make_batch=False,
    )
    task = tasks[0]
    print(f"Tarefa criada: {task.id}")
    if args.run:
        console = Console(interactive=not args.non_interactive, auto_approve=args.auto_approve)
        return 0 if run_task(root, task, console) in ("done", "paused") else 1
    print(f"Para executar: python main.py resume {task.id}")
    return 0


def cmd_batch(args, root: Path) -> int:
    from . import batch as batchmod

    project = None if getattr(args, "todos", False) else (args.project or cfgmod.get_current_project(root))
    if args.batch_cmd == "list":
        batches = batchmod.list_batches(root, project)
        print(f"Projeto: {project or 'todos'}")
        for b in batches:
            print(f"{b['id']:<44} {b['project']:<16} {b['workflow']:<24} {len(b['tasks']):>4} tarefa(s)")
        if not batches:
            print("Nenhum lote.")
        return 0
    batch = batchmod.load_batch(root, args.batch_id, project)
    tasks = batchmod.batch_tasks(root, batch)
    if args.batch_cmd == "status":
        print(f"Lote {batch['id']} ({batch['project']} / {batch['workflow']})\n")
        print("\n".join(batchmod.summarize(root, tasks)))
        return 0
    # run
    console = Console(interactive=not args.non_interactive, auto_approve=args.auto_approve,
                      approve_critical=args.approve_critical)
    backends = batchmod.parse_backends(args.backends)
    if backends:
        known = set(cfgmod.load_config(root).get("backends") or {})
        unknown = [b for b in backends if known and b not in known]
        if unknown:
            raise ConfigError(f"--backends: backend desconhecido: {', '.join(unknown)} (conhecidos: {', '.join(sorted(known))})")
        print("Divisão por backend (" + args.role + "): " + ", ".join(f"{b} até {n}" for b, n in backends.items()))
    results = batchmod.run_batch(root, tasks, run_task, parallel=max(1, args.parallel), console=console,
                                 auto_approve=args.auto_approve, approve_critical=args.approve_critical,
                                 backends=backends, role=args.role)
    print("\n" + "\n".join(batchmod.summarize(root, tasks)))
    bad = [tid for tid, st in results.items() if st not in ("done", "paused")]
    return 0 if not bad else 1


def cmd_control(args, root: Path) -> int:
    task = find_task(root, args.task_id, cfgmod.get_current_project(root))
    action = "pause" if args.command == "pause" else "cancel"
    if task.status in ("done", "cancelled", "failed"):
        print(f"A tarefa {task.id} já está '{task.status}'.")
        return 1
    if task.lock_owner():
        task.request_control(action)
        print(f"Pedido de {'pausa' if action == 'pause' else 'cancelamento'} registrado: a tarefa {task.id} "
              "para ao terminar a etapa atual.")
        return 0
    if action == "cancel":
        task.status = "cancelled"
        task.log(task.current_step or "-", "cancelled", "cancelada pelo usuário (fora de execução)")
        print(f"Tarefa {task.id} cancelada (branch/worktree preservadas).")
    else:
        if task.status != "paused":
            task.status = "paused"
            task.pause_reason = "pausada pelo usuário"
            task.save()
        print(f"Tarefa {task.id} pausada. Para retomar: python main.py resume {task.id}")
    return 0


# --------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="main.py", description="AI Development Orchestrator")
    parser.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--auto-approve", action="store_true",
                        help="aprova etapas não críticas automaticamente (críticas pausam a tarefa)")
    common.add_argument("--non-interactive", action="store_true", help="nunca pergunta; pausa quando precisar de você")
    common.add_argument("--approve-critical", action="store_true",
                        help="aprova também decisões críticas (incorporação, exclusões, revisão reprovada); use só após revisar")

    parser.add_argument("--dry-run", action="store_true", help="simula os agentes (modo interativo)")
    parser.add_argument("--auto-approve", action="store_true", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("run", parents=[common], help="cria e executa uma tarefa")
    p.add_argument("task", nargs="?", default="", help="descrição da tarefa")
    p.add_argument("-p", "--project", help="padrão: o projeto atual (main.py projeto)")
    p.add_argument("-w", "--workflow", default="feature_development")
    p.add_argument("-f", "--file", help="lê a descrição da tarefa de um arquivo")
    p.add_argument("--dry-run", action="store_true", help="agentes simulados, sem git e sem testes")
    p.add_argument("--branch", help="trabalha nesta branch (continua uma branch existente) em vez de criar uma nova")
    p.add_argument("--conta", "--account", dest="account",
                   help="conta Claude desta tarefa (ex.: conta2), definida em backends.claude.accounts")

    p = sub.add_parser("resume", parents=[common], help="retoma uma tarefa pausada")
    p.add_argument("task_id", nargs="?", default="last")
    p.add_argument("--from-step", help="recomeça a partir de uma etapa específica")

    p = sub.add_parser("list", help="lista tarefas do projeto atual")
    p.add_argument("-p", "--project")
    p.add_argument("--todos", action="store_true", help="lista tarefas de todos os projetos")

    p = sub.add_parser("projeto", aliases=["project"], help="mostra ou troca o projeto atual")
    p.add_argument("name", nargs="?", help="projeto a tornar atual")
    p.add_argument("--nenhum", dest="none", action="store_true", help="limpa o projeto atual (mostra todos)")

    p = sub.add_parser("status", help="detalhes de uma tarefa")
    p.add_argument("task_id", nargs="?", default="last")

    sub.add_parser("doctor", help="verifica CLIs, Ollama e projetos")

    p = sub.add_parser("new-project", help="cria um projeto a partir do template")
    p.add_argument("name")
    p.add_argument("--repo", default="")
    p.add_argument("--test", default="")

    # --------- análise de funções PS2 e lotes (comandos novos; os anteriores não mudam)
    p = sub.add_parser("funcoes", aliases=["functions"], help="importa funções e cria tarefas de análise")
    fsub = p.add_subparsers(dest="functions_cmd", required=True)
    fargs = argparse.ArgumentParser(add_help=False)
    fargs.add_argument("-p", "--project", help="padrão: o projeto atual")
    fargs.add_argument("-w", "--workflow", default="ps2_function_analysis")
    fargs.add_argument("--modo", "--mode", dest="mode", choices=["read_only", "propose"], default="read_only",
                       help="read_only (padrão): só documenta; propose: gera propostas, sem aplicar")
    fargs.add_argument("--analista", "--analyst", dest="analyst", help="backend[:modelo] do analista (ex.: claude:opus)")
    fargs.add_argument("--revisor", "--reviewer", dest="reviewer", help="backend[:modelo] do revisor (ex.: codex)")
    fargs.add_argument("--conta", "--account", dest="account",
                       help="conta Claude desta tarefa (ex.: conta2), definida em backends.claude.accounts")
    fargs.add_argument("--listagem", "--listing", dest="listing",
                       help="listagem de disassembly (objdump/Ghidra); só as linhas de cada função entram na tarefa")
    fargs.add_argument("--dry-run", action="store_true", help="tarefas com agentes simulados")
    q = fsub.add_parser("importar", aliases=["import"], parents=[fargs], help="importa TSV/CSV/JSON do Ghidra")
    q.add_argument("file", help="lista de funções")
    q.add_argument("--grupo", "--group-size", dest="group_size", type=int, default=1,
                   help="funções independentes por tarefa (1 a 10; padrão 1)")
    q.add_argument("--contexto-dir", "--context-dir", dest="context_dir",
                   help="pasta com <nome>.s / <nome>.c por função")
    q.add_argument("--simbolos", "--symbols", dest="symbols",
                   help="mapa externo endereço;rótulo;descrição (ex.: mapa.csv do RetroAchievements)")
    q.add_argument("--filtro", "--filter", dest="filter", help="regex sobre o nome da função")
    q.add_argument("--limite", "--limit", dest="limit", type=int, default=0, help="no máximo N funções")
    q.add_argument("--fim-inclusivo", "--end-inclusive", dest="end_inclusive", action="store_true",
                   help="a coluna 'end' da lista é inclusiva")
    q.add_argument("--fim-exclusivo", "--end-exclusive", dest="end_exclusive", action="store_true",
                   help="na lista sem cabeçalho, a 4ª coluna é exclusiva")
    q.add_argument("--max-contexto", "--max-context-chars", dest="max_context_chars", type=int, default=0)
    q.add_argument("--check", action="store_true", help="só valida a lista; não cria tarefas")
    q = fsub.add_parser("trechos", aliases=["chunks"], help="divide uma faixa em trechos de assembly paralelos")
    q.add_argument("files", nargs="+", help="lista(s) de faixas do Ghidra")
    q.add_argument("-p", "--project", help="padrão: o projeto atual")
    q.add_argument("-w", "--workflow", default="ps2_asm_chunk")
    q.add_argument("--inicio", "--start", dest="start", required=True, help="início (hex, inclusivo)")
    q.add_argument("--fim", "--end", dest="end", required=True, help="fim (hex, EXCLUSIVO)")
    q.add_argument("--trechos", "--count", dest="count", type=int, default=0, help="quantidade de trechos")
    q.add_argument("--tamanho", "--size", dest="size", help="tamanho-alvo de cada trecho (ex.: 0x20000)")
    q.add_argument("--check", action="store_true", help="só mostra a divisão; não cria tarefas")
    q.add_argument("--dry-run", action="store_true", help="tarefas com agentes simulados")
    q = fsub.add_parser("dados", aliases=["data"], help="divide as seções de dados do ELF em trechos paralelos")
    q.add_argument("-p", "--project", help="padrão: o projeto atual")
    q.add_argument("-w", "--workflow", default="ps2_data_chunk")
    q.add_argument("--inicio", "--start", dest="start", required=True, help="início (hex, inclusivo)")
    q.add_argument("--fim", "--end", dest="end", required=True, help="fim (hex, EXCLUSIVO)")
    q.add_argument("--tamanho", "--size", dest="size", required=True, help="tamanho-alvo (ex.: 0x10000)")
    q.add_argument("--elf", help="ELF de referência (padrão: vars.reference_elf do projeto)")
    q.add_argument("--pasta", "--dir", dest="dir", default="decomp/asm/ee/data", help="pasta dos arquivos gerados")
    q.add_argument("--check", action="store_true", help="só mostra a divisão; não cria tarefas")
    q.add_argument("--dry-run", action="store_true", help="tarefas com agentes simulados")
    q = fsub.add_parser("adicionar", aliases=["add"], parents=[fargs, common], help="cria a tarefa de uma função")
    q.add_argument("name", help="nome atual da função (ex.: FUN_0031c208)")
    q.add_argument("--inicio", "--start", dest="start", required=True)
    q.add_argument("--fim", "--end", dest="end", help="fim EXCLUSIVO")
    q.add_argument("--tamanho", "--size", dest="size")
    q.add_argument("--assinatura", "--signature", dest="signature")
    q.add_argument("--disasm", "--disasm-file", dest="disasm_file")
    q.add_argument("--pseudocodigo", "--pseudocode-file", dest="pseudocode_file")
    q.add_argument("--fonte", "--source-file", dest="source_file", help="arquivo-fonte da função no repositório")
    q.add_argument("--notas", "--notes", dest="notes")
    q.add_argument("--executar", "--run", dest="run", action="store_true", help="executa logo após criar")

    p = sub.add_parser("lote", aliases=["batch"], help="executa e acompanha lotes de tarefas")
    bsub = p.add_subparsers(dest="batch_cmd", required=True)
    q = bsub.add_parser("list", help="lista os lotes")
    q.add_argument("-p", "--project")
    q.add_argument("--todos", action="store_true")
    q = bsub.add_parser("status", help="situação das tarefas de um lote")
    q.add_argument("batch_id", nargs="?", default="last")
    q.add_argument("-p", "--project")
    q = bsub.add_parser("run", parents=[common], help="executa as tarefas pendentes do lote")
    q.add_argument("batch_id", nargs="?", default="last")
    q.add_argument("-p", "--project")
    q.add_argument("--paralelo", "--parallel", dest="parallel", type=int, default=1,
                   help="tarefas simultâneas (padrão 1 = serial; limitado por parallel.max_tasks do projeto)")
    q.add_argument("--backends", default="",
                   help="divide as tarefas entre backends, com vagas por backend (ex.: codex:3,claude:2)")
    q.add_argument("--papel", "--role", dest="role", default="developer",
                   help="papel que recebe o backend da divisão (padrão: developer)")

    for name, text in (("pause", "pede a pausa de uma tarefa (ao fim da etapa atual)"),
                       ("cancel", "cancela uma tarefa (ao fim da etapa atual), preservando branch/worktree")):
        q = sub.add_parser(name, help=text)
        q.add_argument("task_id")

    p = sub.add_parser("limpar", aliases=["clean"],
                       help="apaga tarefas concluídas, suas worktrees e branches já integradas (lista antes)")
    p.add_argument("-p", "--project", help="padrão: o projeto atual")
    p.add_argument("--todos", action="store_true", help="todos os projetos")
    p.add_argument("--confirmar", "--confirm", dest="confirm", action="store_true",
                   help="apaga de fato (sem isso, só lista)")
    p.add_argument("--antes-de", "--before", dest="before", help="só tarefas atualizadas antes desta data (AAAA-MM-DD)")
    p.add_argument("--manter-branches", "--keep-branches", dest="keep_branches", action="store_true",
                   help="não apaga branches")
    p.add_argument("--detalhes", action="store_true", help="lista cada item")

    p = sub.add_parser("ui", help="abre a interface web local")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true", help="não abre o navegador automaticamente")
    p.add_argument("--host", default="127.0.0.1",
                   help="interface de escuta (padrão 127.0.0.1; fora do loopback exige a chave de acesso)")
    p.add_argument("--remoto", "--remote", dest="remote", action="store_true",
                   help="atalho para --host 0.0.0.0: acesso pelo celular na rede local ou Tailscale")
    return parser


def cmd_clean(args, root: Path) -> int:
    from datetime import date

    from . import cleanup

    before = None
    if args.before:
        try:
            before = date.fromisoformat(args.before)
        except ValueError:
            print(f"Erro: data inválida em --antes-de: {args.before} (use AAAA-MM-DD)", file=sys.stderr)
            return 2
    names = ([d.name for d in sorted((root / "projects").iterdir()) if (d / "project.yaml").is_file() and not d.name.startswith("_")]
             if args.todos else [resolve_project(args.project, root)])
    problems = 0
    for name in names:
        project = cfgmod.load_project(name, root)
        plan = cleanup.plan_cleanup(project, before=before, branches=not args.keep_branches)
        print(f"== {name}: {len(plan.tasks)} tarefa(s), {len(plan.worktrees)} worktree(s), "
              f"{len(plan.branches)} branch(es), {len(plan.loose_files)} arquivo(s) solto(s)")
        if args.detalhes:
            for t in plan.tasks:
                print(f"  tarefa   {t.status:<9} {t.id}")
            for w in plan.worktrees:
                print(f"  worktree {w}")
            for b in plan.branches:
                print(f"  branch   {b}")
            for f in plan.loose_files:
                print(f"  arquivo  {f.name}")
        for k in plan.kept:
            print(f"  mantido: {k}")
        if args.confirm and (plan.tasks or plan.worktrees or plan.branches or plan.loose_files):
            problems += cleanup.apply_cleanup(project, plan)
    if not args.confirm:
        print()
        print("Nada foi apagado. Use --detalhes para ver os itens e --confirmar para apagar.")
    return 1 if problems else 0


def cmd_ui(args, root: Path) -> int:
    from .webui import serve  # import tardio: a CLI não depende do servidor

    host = "0.0.0.0" if args.remote else args.host
    return serve(root, port=args.port, open_browser=not args.no_browser, host=host)


COMMANDS = {
    None: cmd_interactive,
    "run": cmd_run,
    "resume": cmd_resume,
    "list": cmd_list,
    "status": cmd_status,
    "doctor": cmd_doctor,
    "new-project": cmd_new_project,
    "ui": cmd_ui,
    "projeto": cmd_project,
    "project": cmd_project,
    "funcoes": lambda a, r: {"importar": cmd_functions_import, "import": cmd_functions_import,
                             "trechos": cmd_functions_chunks, "chunks": cmd_functions_chunks,
                             "dados": cmd_functions_data, "data": cmd_functions_data}.get(
        a.functions_cmd, cmd_functions_add)(a, r),
    "lote": cmd_batch,
    "pause": cmd_control,
    "cancel": cmd_control,
    "limpar": cmd_clean,
    "clean": cmd_clean,
}
COMMANDS["functions"] = COMMANDS["funcoes"]
COMMANDS["batch"] = COMMANDS["lote"]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return COMMANDS[args.command](args, Path(args.root))
    except ConfigError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrompido. Use 'python main.py resume last' para continuar.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
