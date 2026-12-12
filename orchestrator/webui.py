"""Interface web local do orquestrador (somente biblioteca padrão).

    python main.py ui            abre http://127.0.0.1:8765 no navegador
    python main.py ui --remoto   aceita acesso de outros aparelhos (celular)

Cada tarefa roda numa thread própria. O motor (Engine) é o mesmo da linha de
comando; a diferença é o console: o WebConsole, em vez de perguntar no
terminal, publica a pergunta pendente (aprovação ou handoff manual) e espera a
resposta enviada pela página.

Segurança: escuta só em 127.0.0.1, confere o cabeçalho Host (contra DNS
rebinding) e exige um token aleatório em toda requisição de escrita (contra
sites de terceiros que tentem disparar ações no localhost).

Modo remoto (--host 0.0.0.0 ou --remoto): escuta em todas as interfaces (rede
local, Tailscale). Aí o Host não é conferido, mas toda requisição exige uma
chave de acesso: o link impresso no terminal traz ?key=..., que vira um cookie
HttpOnly/SameSite=Strict. A chave fica em .webui_key (fora do git) para o
favorito do celular continuar valendo depois de reiniciar.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import threading
import time
import traceback
import webbrowser
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import config as cfgmod
from . import gitutils
from .config import ConfigError
from .integrations import BackendError, make_backend
from .state import Task
from .ui import Console, Decision
from .workflow import Engine

STATIC_DIR = Path(__file__).with_name("web")
MAX_BODY = 4 * 1024 * 1024


# =================================================================== console
class WebConsole(Console):
    """Console que registra eventos para a página e espera decisões vindas dela."""

    def __init__(self) -> None:
        super().__init__(interactive=True, auto_approve=False, color=False, quiet_stream=True)
        self.events: deque = deque(maxlen=4000)
        self._seq = 0
        self.pending: dict | None = None
        self._pending_seq = 0
        self._answer: dict | None = None
        self._closed = False
        self._cond = threading.Condition()

    # ------------------------------------------------------------ eventos
    def _emit(self, level: str, text: str) -> None:
        with self._cond:
            self._seq += 1
            self.events.append({"seq": self._seq, "ts": time.strftime("%H:%M:%S"), "level": level, "text": text})
        if level != "stream":
            print(f"   [{level}] {text.splitlines()[0] if text else ''}")

    def events_since(self, seq: int) -> list:
        with self._cond:
            return [e for e in self.events if e["seq"] > seq]

    def header(self, text: str) -> None:
        self._emit("header", text)

    def step(self, step: dict, visit: int) -> None:
        label = step.get("title") or step["id"]
        self._emit("step", f"{label}" + (f" (rodada {visit})" if visit > 1 else ""))

    def info(self, text: str) -> None:
        self._emit("info", text)

    def success(self, text: str) -> None:
        self._emit("success", text)

    def warn(self, text: str) -> None:
        self._emit("warn", text)

    def error(self, text: str) -> None:
        self._emit("error", text)

    def stream(self, line: str) -> None:
        self._emit("stream", line.rstrip("\n"))

    # ------------------------------------------------------------ esperas
    def _wait(self, pending: dict) -> dict:
        with self._cond:
            self._pending_seq += 1
            self.pending = {**pending, "id": self._pending_seq, "since": time.strftime("%H:%M:%S")}
            self._answer = None
            while self._answer is None and not self._closed:
                self._cond.wait(timeout=1)
            answer = self._answer or {"action": "pause"}
            self.pending = None
            self._answer = None
            return answer

    def answer(self, pending_id: int, payload: dict) -> bool:
        with self._cond:
            if not self.pending or self.pending["id"] != pending_id:
                return False
            self._answer = payload
            self._cond.notify_all()
            return True

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def ask_approval(self, message: str, critical: bool = False, files: list | None = None,
                     allow_close: bool = False, labels: dict | None = None) -> Decision:
        names = [Path(f).name for f in (files or []) if f and Path(f).exists()]
        self._emit("wait", ("Aprovação obrigatória: " if critical else "Aprovação: ") + message.strip().splitlines()[0])
        ans = self._wait({"kind": "approval", "message": message.strip(), "critical": bool(critical), "files": names,
                          "allow_close": bool(allow_close), "labels": labels or {}})
        action = ans.get("action", "pause")
        allowed = ("approve", "reject", "pause", "close") if allow_close else ("approve", "reject", "pause")
        if action not in allowed:
            action = "pause"
        return Decision(action, (ans.get("feedback") or "").strip())

    def manual_handoff(self, role: str, mode: str, prompt_file: Path, resp_file: Path, cwd) -> str:
        self._emit("wait", f"Handoff manual para '{role}': cole a resposta na página")
        ans = self._wait({
            "kind": "manual",
            "role": role,
            "mode": mode,
            "cwd": str(cwd),
            "prompt": prompt_file.read_text(encoding="utf-8"),
            "prompt_file": str(prompt_file),
        })
        if ans.get("action") == "submit" and (ans.get("text") or "").strip():
            resp_file.write_text(ans["text"].strip() + "\n", encoding="utf-8")
            return "ok"
        return "pause"

    def ask(self, prompt: str, default: str = "") -> str:
        ans = self._wait({"kind": "input", "message": prompt})
        return (ans.get("text") or default) if ans.get("action") == "submit" else "p"

    def ask_multiline(self, prompt: str) -> str:
        return self.ask(prompt)


# ==================================================================== runner
class Runner:
    """Executa tarefas em threads; uma tarefa ativa por projeto (mesmo repositório git)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.lock = threading.Lock()
        self.runs: dict[str, dict] = {}

    def run_info(self, task_id: str) -> dict | None:
        return self.runs.get(task_id)

    def is_running(self, task_id: str) -> bool:
        run = self.runs.get(task_id)
        return bool(run and run["thread"].is_alive())

    def start(self, task: Task) -> None:
        with self.lock:
            if self.is_running(task.id):
                raise ValueError("esta tarefa já está em execução")
            owner = task.lock_owner()
            if owner and owner != os.getpid():
                raise ValueError(f"esta tarefa está em execução em outro processo (PID {owner}), "
                                 "provavelmente no terminal; continue por lá ou encerre aquele processo")
            project = cfgmod.load_project(task.project, self.root)
            same = [(tid, run) for tid, run in self.runs.items()
                    if run["thread"].is_alive() and run["project"] == task.project]
            if same and project.max_parallel_tasks <= 1:
                # Padrão (parallel.max_tasks ausente ou 1): uma tarefa por projeto, como sempre.
                raise ValueError(f"o projeto {task.project} já tem uma tarefa em execução ({same[0][0]})")
            slot = None
            if project.max_parallel_tasks > 1:
                from . import batch as batchmod

                slot = batchmod.slot_for(task, project, cfgmod.load_workflow(task.workflow, self.root))
                reason = batchmod.conflict(slot, [run["slot"] for _, run in same if run.get("slot")],
                                           project.max_parallel_tasks)
                if reason:
                    raise ValueError(reason)
            console = WebConsole()

            def work() -> None:
                try:
                    project = cfgmod.load_project(task.project, self.root)
                    cfg = cfgmod.config_for_project(cfgmod.load_config(self.root), project)
                    workflow = cfgmod.load_workflow(task.workflow, self.root)
                    console.header(f"{project.name} / {workflow['name']}")
                    Engine(cfg, project, workflow, task, console).run()
                except Exception as exc:  # falha inesperada: registra e pausa
                    console.error(f"falha inesperada: {exc}")
                    console.stream(traceback.format_exc())
                    try:
                        task.status = "paused"
                        task.log(task.current_step or "-", "error", str(exc))
                    except Exception:
                        pass

            thread = threading.Thread(target=work, daemon=True, name=f"task-{task.id}")
            self.runs[task.id] = {"thread": thread, "console": console, "project": task.project, "slot": slot}
            thread.start()

    def shutdown(self) -> None:
        for run in self.runs.values():
            run["console"].close()
        for run in self.runs.values():
            run["thread"].join(timeout=5)


# ================================================================== consultas
def _all_tasks(root: Path) -> list[Task]:
    tasks = []
    for state in (Path(root) / "projects").glob("*/tasks/*/state.json"):
        try:
            tasks.append(Task.load(state.parent))
        except Exception:
            continue
    return sorted(tasks, key=lambda t: t.created_at, reverse=True)


def _find(root: Path, task_id: str) -> Task:
    if not re.fullmatch(r"[\w\-]+", task_id or ""):
        raise KeyError(task_id)
    for state in (Path(root) / "projects").glob(f"*/tasks/{task_id}/state.json"):
        return Task.load(state.parent)
    raise KeyError(task_id)


def _display_status(task: Task, runner: Runner) -> str:
    if runner.is_running(task.id):
        console = runner.runs[task.id]["console"]
        return "waiting" if console.pending else "running"
    owner = task.lock_owner()
    if owner and owner != os.getpid():
        return "elsewhere"  # rodando em outro processo (ex.: terminal)
    if task.status == "running":
        return "interrupted"
    return task.status


def _summary(task: Task, runner: Runner) -> dict:
    return {
        "id": task.id,
        "title": task.request.strip().splitlines()[0][:120] if task.request.strip() else task.id,
        "project": task.project,
        "workflow": task.workflow,
        "status": _display_status(task, runner),
        "current_step": task.current_step,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "dry_run": task.dry_run,
        "batch": task.batch,
        "validation": {k: task.validation.get(k) for k in ("status", "byte_match")} if task.validation else None,
    }


def _detail(task: Task, runner: Runner, root: Path, since: int) -> dict:
    data = _summary(task, runner)
    try:
        steps = cfgmod.load_workflow(task.workflow, root)["steps"]
    except ConfigError:
        steps = []
    data["steps"] = [
        {
            "id": s["id"],
            "title": s.get("title") or s["id"],
            "type": s["type"],
            "role": s.get("role"),
            "only_on_failure": bool(s.get("only_on_failure")),
            "visits": int(task.visits.get(s["id"], 0)),
        }
        for s in steps
    ]
    arts = []
    for name, filename in task.artifacts.items():
        path = task.dir / filename
        if path.exists():
            arts.append({"name": name, "file": filename, "mtime": path.stat().st_mtime, "size": path.stat().st_size})
    data.update({
        "request": task.request,
        "artifacts": arts,
        "history": task.history[-200:],
        "branch": task.branch,
        "base_branch": task.base_branch,
        "merged": task.merged,
        "last_failure": task.last_failure[-4000:],
        "pause_reason": task.pause_reason,
        "human_requests": task.feedback.get("human_requests", ""),
        "dir": str(task.dir),
        "pending": None,
        "events": [],
        "events_seq": since,
    })
    run = runner.run_info(task.id)
    if run:
        console: WebConsole = run["console"]
        data["pending"] = console.pending if run["thread"].is_alive() else None
        events = console.events_since(since)
        data["events"] = events
        data["events_seq"] = events[-1]["seq"] if events else since
    return data


def _diff(task: Task, root: Path) -> dict:
    project = cfgmod.load_project(task.project, root)
    if not (project.has_repo and gitutils.is_repo(project.repo) and task.branch):
        return {"available": False, "reason": "sem branch ou repositório git para esta tarefa"}
    if not gitutils.branch_exists(project.repo, task.branch):
        return {"available": False, "reason": f"a branch {task.branch} não existe mais"}
    base = task.base_commit or gitutils.EMPTY_TREE
    stat = gitutils._git(project.repo, "diff", "--stat", base, task.branch, check=False).stdout
    diff = gitutils._git(project.repo, "diff", base, task.branch, check=False).stdout
    limit = 400_000
    truncated = len(diff) > limit
    return {"available": True, "stat": stat, "diff": diff[:limit], "truncated": truncated, "branch": task.branch}


def _meta(root: Path) -> dict:
    cfg = cfgmod.load_config(root)
    projects = []
    for name in cfgmod.list_projects(root):
        try:
            p = cfgmod.load_project(name, root)
            projects.append({"name": name, "description": p.description, "has_repo": p.has_repo,
                             "test_command": p.test_command})
        except ConfigError:
            continue
    agents = {}
    console = Console(interactive=False, quiet_stream=True)
    for role, rcfg in cfg["agents"].items():
        name = rcfg.get("backend")
        try:
            ok, msg = make_backend(name, cfg, console, role).available()
        except BackendError as exc:
            ok, msg = False, str(exc)
        agents[role] = {"backend": name, "ok": ok, "detail": msg}
    return {"projects": projects, "workflows": cfgmod.list_workflows(root), "agents": agents,
            "current_project": cfgmod.get_current_project(root)}


# ==================================================================== servidor
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
KEY_FILE = ".webui_key"
COOKIE = "orq_key"


def load_access_key(root: Path) -> str:
    """Chave do modo remoto: lida de .webui_key ou criada na primeira vez."""
    path = root / KEY_FILE
    try:
        key = path.read_text(encoding="utf-8").strip()
        if len(key) >= 16:
            return key
    except OSError:
        pass
    key = secrets.token_urlsafe(24)
    path.write_text(key + "\n", encoding="utf-8")
    return key


def _cookie_value(header: str, name: str) -> str:
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""


LOGIN_PAGE = """<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Orquestrador</title></head>
<body style="font:16px system-ui,sans-serif;max-width:480px;margin:18vh auto;padding:0 20px">
<h2>Orquestrador</h2><p>Acesso remoto exige a chave. Abra o link com <code>?key=</code>
que aparece no terminal ao iniciar <code>python main.py ui --remoto</code>.</p></body></html>"""


def make_handler(root: Path, runner: Runner, token: str, port: int, access_key: str | None = None):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    index_template = (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        server_version = "Orquestrador/1.0"

        def log_message(self, fmt, *args):  # silencia o log por requisição
            pass

        # ------------------------------------------------------- respostas
        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, status: int = 200) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _error(self, status: int, message: str) -> None:
            self._json({"error": message}, status)

        def _host_ok(self) -> bool:
            if access_key:  # modo remoto: quem protege é a chave (cookie), não o Host
                return True
            return self.headers.get("Host", "") in allowed_hosts

        def _key_ok(self) -> bool:
            if not access_key:
                return True
            return secrets.compare_digest(_cookie_value(self.headers.get("Cookie", ""), COOKIE), access_key)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ValueError("requisição grande demais")
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError("JSON inválido")
            return data

        # -------------------------------------------------------------- GET
        def do_GET(self):
            if not self._host_ok():
                return self._error(HTTPStatus.FORBIDDEN, "host não permitido")
            url = urlparse(self.path)
            path = url.path
            query = parse_qs(url.query)
            if access_key and path in ("/", "/index.html"):
                given = (query.get("key") or [""])[0]
                if given and secrets.compare_digest(given, access_key):
                    # Grava o cookie e tira a chave da barra de endereço.
                    self.send_response(HTTPStatus.SEE_OTHER)
                    self.send_header("Set-Cookie", f"{COOKIE}={access_key}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict")
                    self.send_header("Location", "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not self._key_ok():
                    return self._send(HTTPStatus.UNAUTHORIZED, LOGIN_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if not self._key_ok():
                return self._error(HTTPStatus.UNAUTHORIZED, "chave de acesso ausente ou inválida")
            try:
                if path in ("/", "/index.html"):
                    html = index_template.replace("__ORQ_TOKEN__", token)
                    return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/api/meta":
                    return self._json(_meta(root))
                if path == "/api/tasks":
                    return self._json([_summary(t, runner) for t in _all_tasks(root)])
                m = re.fullmatch(r"/api/tasks/([\w\-]+)", path)
                if m:
                    since = int((query.get("since") or ["0"])[0] or 0)
                    return self._json(_detail(_find(root, m.group(1)), runner, root, since))
                m = re.fullmatch(r"/api/tasks/([\w\-]+)/diff", path)
                if m:
                    return self._json(_diff(_find(root, m.group(1)), root))
                m = re.fullmatch(r"/api/tasks/([\w\-]+)/file", path)
                if m:
                    task = _find(root, m.group(1))
                    name = (query.get("name") or [""])[0]
                    if name not in set(task.artifacts.values()):
                        return self._error(HTTPStatus.NOT_FOUND, "arquivo não pertence à tarefa")
                    text = (task.dir / name).read_text(encoding="utf-8", errors="replace")
                    return self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8")
                return self._error(HTTPStatus.NOT_FOUND, "não encontrado")
            except KeyError:
                return self._error(HTTPStatus.NOT_FOUND, "tarefa não encontrada")
            except Exception as exc:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

        # ------------------------------------------------------------- POST
        def do_POST(self):
            if not self._host_ok():
                return self._error(HTTPStatus.FORBIDDEN, "host não permitido")
            if not self._key_ok():
                return self._error(HTTPStatus.UNAUTHORIZED, "chave de acesso ausente ou inválida")
            if not secrets.compare_digest(self.headers.get("X-Orq-Token", ""), token):
                return self._error(HTTPStatus.FORBIDDEN, "token inválido")
            path = urlparse(self.path).path
            try:
                body = self._body()
                if path == "/api/settings":
                    name = body.get("current_project") or None
                    cfgmod.set_current_project(name, root)
                    return self._json({"current_project": cfgmod.get_current_project(root)})
                if path == "/api/tasks":
                    project = cfgmod.load_project(body.get("project", ""), root)
                    workflow = body.get("workflow") or "feature_development"
                    cfgmod.load_workflow(workflow, root)
                    request = (body.get("request") or "").strip()
                    if not request:
                        return self._error(HTTPStatus.BAD_REQUEST, "descreva a tarefa")
                    task = Task.create(project.tasks_dir, project.name, workflow, request,
                                       dry_run=bool(body.get("dry_run")))
                    runner.start(task)
                    return self._json({"id": task.id}, HTTPStatus.CREATED)
                m = re.fullmatch(r"/api/tasks/([\w\-]+)/control", path)
                if m:
                    task = _find(root, m.group(1))
                    action = body.get("action")
                    if action not in ("pause", "cancel"):
                        return self._error(HTTPStatus.BAD_REQUEST, "ação deve ser pause ou cancel")
                    if not (runner.is_running(task.id) or task.lock_owner()):
                        return self._error(HTTPStatus.CONFLICT, "a tarefa não está em execução")
                    task.request_control(action)
                    run = runner.run_info(task.id)
                    if run and run["console"].pending:
                        # Aguardando uma decisão: responder "pausar" libera a tarefa agora.
                        run["console"].answer(run["console"].pending["id"], {"action": "pause"})
                    return self._json({"ok": True})
                m = re.fullmatch(r"/api/tasks/([\w\-]+)/(start|answer)", path)
                if m:
                    task = _find(root, m.group(1))
                    if m.group(2) == "start":
                        if task.status in ("done", "cancelled"):
                            return self._error(HTTPStatus.CONFLICT, f"tarefa já está '{task.status}'")
                        runner.start(task)
                        return self._json({"ok": True})
                    run = runner.run_info(task.id)
                    if not run or not run["thread"].is_alive():
                        return self._error(HTTPStatus.CONFLICT, "a tarefa não está aguardando resposta")
                    if not run["console"].answer(int(body.get("pending_id") or 0), body):
                        return self._error(HTTPStatus.CONFLICT, "essa pergunta já foi respondida ou mudou")
                    return self._json({"ok": True})
                return self._error(HTTPStatus.NOT_FOUND, "não encontrado")
            except KeyError:
                return self._error(HTTPStatus.NOT_FOUND, "tarefa não encontrada")
            except (ValueError, ConfigError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, str(exc))
            except Exception as exc:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    return Handler


def make_server(root: Path, port: int = 8765, host: str = "127.0.0.1", access_key: str | None = None):
    """Cria o servidor (sem iniciar). Retorna (server, runner, token).

    Fora do loopback a chave de acesso é obrigatória (lida/criada em .webui_key
    se não vier)."""
    if host not in LOOPBACK_HOSTS and not access_key:
        access_key = load_access_key(root)
    token = secrets.token_urlsafe(24)
    runner = Runner(root)
    server = ThreadingHTTPServer((host, port), BaseHTTPRequestHandler)
    # port=0 escolhe uma porta livre; os hosts permitidos usam a porta real.
    server.RequestHandlerClass = make_handler(root, runner, token, server.server_address[1], access_key)
    server.access_key = access_key
    server.daemon_threads = True
    return server, runner, token


def _local_ips() -> list[str]:
    """IPv4 desta máquina (rede local, Tailscale 100.x), sem o loopback."""
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:  # IP da rota padrão (não envia nada; UDP só escolhe a interface)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    ips = {ip for ip in ips if not ip.startswith("127.")}
    return sorted(ips, key=lambda ip: (not ip.startswith("100."), ip))


def serve(root: Path, port: int = 8765, open_browser: bool = True, host: str = "127.0.0.1") -> int:
    try:
        server, runner, _ = make_server(root, port, host=host)
    except OSError as exc:
        print(f"Não foi possível usar a porta {port}: {exc}. Tente: python main.py ui --port 8766")
        return 1
    url = f"http://127.0.0.1:{port}/"
    print(f"Interface do orquestrador em {url}")
    if server.access_key:
        print("Acesso remoto ligado. No celular, abra um destes links (e salve nos favoritos):")
        targets = _local_ips() if host in ("0.0.0.0", "") else [host]
        for ip in targets:
            tag = "  (Tailscale)" if ip.startswith("100.") else ""
            print(f"  http://{ip}:{port}/?key={server.access_key}{tag}")
        print(f"A chave fica em {KEY_FILE}; apague o arquivo para gerar outra.")
        url = f"http://127.0.0.1:{port}/?key={server.access_key}"
    print("No VS Code: Ctrl+Shift+P > 'Simple Browser: Show' e cole o endereço.")
    print("Ctrl+C para encerrar (tarefas aguardando você ficam pausadas e podem ser retomadas).")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nEncerrando...")
    finally:
        runner.shutdown()
        server.server_close()
    return 0
