"""Testes da interface web: fluxo completo por HTTP com agentes simulados.

Rodar: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_orchestrator import PY, Sandbox, git  # noqa: E402

from orchestrator.webui import WebConsole, make_server  # noqa: E402


class WebConsoleTests(unittest.TestCase):
    def test_approval_waits_for_answer(self):
        console = WebConsole()
        result = {}
        th = threading.Thread(target=lambda: result.setdefault("d", console.ask_approval("Aprovar?", critical=True)))
        th.start()
        for _ in range(100):
            if console.pending:
                break
            time.sleep(0.01)
        self.assertEqual(console.pending["kind"], "approval")
        self.assertTrue(console.pending["critical"])
        self.assertFalse(console.answer(console.pending["id"] + 1, {"action": "approve"}))  # id errado
        self.assertTrue(console.answer(console.pending["id"], {"action": "reject", "feedback": "mudar X"}))
        th.join(2)
        self.assertEqual(result["d"].action, "reject")
        self.assertEqual(result["d"].feedback, "mudar X")
        self.assertIsNone(console.pending)

    def test_close_releases_waits_as_pause(self):
        console = WebConsole()
        result = {}
        th = threading.Thread(target=lambda: result.setdefault("d", console.ask_approval("Aprovar?")))
        th.start()
        time.sleep(0.05)
        console.close()
        th.join(3)
        self.assertEqual(result["d"].action, "pause")


class WebServerTests(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        self.server, self.runner, self.token = make_server(self.sb.root, port=0)
        self.port = self.server.server_address[1]
        self.th = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.th.start()

    def tearDown(self):
        self.runner.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.sb.cleanup()

    def call(self, path, body=None, token=True, host=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Orq-Token"] = self.token
        if host:
            headers["Host"] = host
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
            method="POST" if body is not None else "GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if "json" in r.headers.get("Content-Type", "") else raw)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def wait_for(self, task_id, cond, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, d = self.call(f"/api/tasks/{task_id}")
            if cond(d):
                return d
            time.sleep(0.1)
        self.fail(f"timeout esperando condição; último estado: {d.get('status')} / {d.get('current_step')} / {d.get('pending')}")

    def test_current_project_setting(self):
        status, meta = self.call("/api/meta")
        self.assertIsNone(meta["current_project"])
        self.assertEqual(self.call("/api/settings", {"current_project": "Demo"})[1]["current_project"], "Demo")
        self.assertEqual(self.call("/api/meta")[1]["current_project"], "Demo")
        status, _ = self.call("/api/settings", {"current_project": "NaoExiste"})
        self.assertEqual(status, 400)
        self.assertEqual(self.call("/api/settings", {"current_project": None})[1]["current_project"], None)
        status, _ = self.call("/api/settings", {"current_project": "Demo"}, token=False)
        self.assertEqual(status, 403)

    def test_security_checks(self):
        status, _ = self.call("/api/tasks", {"project": "Demo", "request": "x"}, token=False)
        self.assertEqual(status, 403)
        status, _ = self.call("/api/tasks", host="evil.example.com")
        self.assertEqual(status, 403)
        status, html = self.call("/")
        self.assertEqual(status, 200)
        self.assertIn(self.token, html)
        status, _ = self.call("/api/tasks/../../etc/file?name=x")
        self.assertEqual(status, 404)

    def test_full_flow_through_http(self):
        status, meta = self.call("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual([p["name"] for p in meta["projects"]], ["Demo"])

        status, r = self.call("/api/tasks", {"project": "Demo", "workflow": "feature_development",
                                             "request": "Adicionar recurso de teste"})
        self.assertEqual(status, 201)
        tid = r["id"]

        # 1) aprovação do plano
        d = self.wait_for(tid, lambda d: d["pending"] and d["pending"]["kind"] == "approval")
        self.assertEqual(d["status"], "waiting")
        self.assertEqual(d["current_step"], "approve_plan")
        self.assertIn("plan.md", d["pending"]["files"])
        status, plan = self.call(f"/api/tasks/{tid}/file?name=plan.md")
        self.assertEqual(status, 200)
        self.assertIn("Plano", plan)
        status, _ = self.call(f"/api/tasks/{tid}/file?name=state.json")
        self.assertEqual(status, 404)  # só artefatos da tarefa
        self.assertEqual(self.call(f"/api/tasks/{tid}/answer", {"pending_id": d["pending"]["id"], "action": "approve"})[0], 200)

        # 2) merge (crítico)
        d = self.wait_for(tid, lambda d: d["pending"] and d["current_step"] == "merge")
        self.assertTrue(d["pending"]["critical"])
        status, diff = self.call(f"/api/tasks/{tid}/diff")
        self.assertTrue(diff["available"])
        self.assertIn("MOCK_CHANGE.md", diff["stat"])
        self.assertEqual(self.call(f"/api/tasks/{tid}/answer", {"pending_id": d["pending"]["id"], "action": "approve"})[0], 200)

        d = self.wait_for(tid, lambda d: d["status"] == "done")
        self.assertTrue(d["merged"])
        self.assertEqual(git(self.sb.repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertTrue(any(e["level"] == "step" for e in d["events"]))

    def test_reject_feedback_and_pause_resume(self):
        _, r = self.call("/api/tasks", {"project": "Demo", "request": "Outra tarefa"})
        tid = r["id"]
        d = self.wait_for(tid, lambda d: d["pending"] and d["current_step"] == "approve_plan")
        self.call(f"/api/tasks/{tid}/answer", {"pending_id": d["pending"]["id"], "action": "reject", "feedback": "detalhar testes"})
        d = self.wait_for(tid, lambda d: d["pending"] and d["current_step"] == "approve_plan" and d["pending"]["id"] != 1)
        self.assertEqual(next(s for s in d["steps"] if s["id"] == "plan")["visits"], 2)

        # pausar e retomar
        self.call(f"/api/tasks/{tid}/answer", {"pending_id": d["pending"]["id"], "action": "pause"})
        d = self.wait_for(tid, lambda d: d["status"] == "paused")
        self.assertEqual(self.call(f"/api/tasks/{tid}/start", {})[0], 200)
        d = self.wait_for(tid, lambda d: d["pending"] and d["current_step"] == "approve_plan")
        # uma tarefa por projeto
        status, err = self.call("/api/tasks", {"project": "Demo", "request": "Concorrente"})
        self.assertEqual(status, 400)
        self.assertIn("já tem uma tarefa", err["error"])



class RemoteModeTests(unittest.TestCase):
    """Modo remoto: sem conferir Host, mas toda requisição exige a chave (cookie)."""

    def setUp(self):
        self.sb = Sandbox(f"{PY} -c \"print('ok')\"")
        self.server, self.runner, self.token = make_server(self.sb.root, port=0, access_key="k" * 24)
        self.port = self.server.server_address[1]
        self.th = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.th.start()

    def tearDown(self):
        self.runner.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.sb.cleanup()

    def get(self, path, cookie=None, host=None):
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        if host:
            headers["Host"] = host

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None

        opener = urllib.request.build_opener(NoRedirect)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers)
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, r.headers, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read().decode()

    def test_key_required_and_cookie_flow(self):
        status, _, _ = self.get("/api/tasks", host="192.168.0.10:8765")
        self.assertEqual(status, 401)
        status, _, body = self.get("/")
        self.assertEqual(status, 401)
        self.assertNotIn(self.token, body)
        status, _, _ = self.get("/?key=errada")
        self.assertEqual(status, 401)
        status, headers, _ = self.get("/?key=" + "k" * 24)
        self.assertEqual(status, 303)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        cookie = "orq_key=" + "k" * 24
        status, _, body = self.get("/", cookie=cookie, host="100.64.0.5:8765")
        self.assertEqual(status, 200)
        self.assertIn(self.token, body)
        status, _, _ = self.get("/api/tasks", cookie=cookie, host="100.64.0.5:8765")
        self.assertEqual(status, 200)

    def test_post_needs_key_and_token(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/settings", data=b"{}", method="POST",
            headers={"Content-Type": "application/json", "X-Orq-Token": self.token})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 401)


if __name__ == "__main__":
    unittest.main()
