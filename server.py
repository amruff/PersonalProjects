"""Local web app. Standard library only; `anthropic` is needed just for the AI chat.

Single user, bound to this machine. It has no login, so do not expose it to a network.
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from variance import engine
from variance.agent import AgentSession, fingerprint
from variance.engine import DataError
from variance.tools import Workspace

ROOT = Path(__file__).parent
STATE = ROOT / "state"
SAMPLE = ROOT / "data" / "sample_fintech.csv"
MAX_BODY = 5_000_000


class App:
    def __init__(self, state_dir: Path = STATE, client_factory=None):
        self.state_dir = state_dir
        self.client_factory = client_factory or self._default_client
        self.workspace = Workspace(engine.load_csv(SAMPLE), state_dir, SAMPLE.name)
        self.session: AgentSession | None = None
        self.chat_lock = threading.Lock()

    @staticmethod
    def _default_client():
        import anthropic
        return anthropic.Anthropic()

    def ai_status(self) -> dict:
        config = self.state_dir / "agent.json"
        if not config.exists():
            return {"ready": False, "reason": "AI is not set up yet. See README, step 2."}
        if json.loads(config.read_text()).get("fingerprint") != fingerprint():
            return {"ready": False, "reason": "The agent changed. Run setup_agent.py again."}
        return {"ready": True, "reason": ""}

    def load(self, text: str, name: str) -> None:
        self.workspace = Workspace(engine.load_csv(text), self.state_dir, name)
        self.session = None  # an old conversation must not mix datasets
        self.workspace.audit("dataset_loaded", rows=len(self.workspace.dataset.rows))

    def dashboard(self, start: str | None, end: str | None) -> dict:
        ws = self.workspace
        ds = ws.dataset
        return {"source": ws.source, "closed": ds.closed, "summary": engine.summary(ds, start, end),
                "lines": engine.variances(ds, start, end)["lines"], "trend": engine.trend(ds),
                "forecast": engine.forecast(ds), "issues": ds.issues, "ai": self.ai_status(),
                "brief": engine.rules_brief(ds, start, end),
                "drafts": [d for d in ws.drafts() if d["dataset"] == ws.source]}

    def chat(self, question: str):
        if not self.session:
            config = json.loads((self.state_dir / "agent.json").read_text())
            self.session = AgentSession(self.client_factory(), config, self.workspace)
        failed = False
        for event in self.session.ask(question):
            if event["kind"] == "error":
                failed = True
            yield event
        if failed:
            self.session = None


class Handler(BaseHTTPRequestHandler):
    app: App
    server_version = "BudgetVariance"

    def log_message(self, *args) -> None:
        pass

    def _send(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value: object, status: int = 200) -> None:
        self._send(status, json.dumps(value).encode(), "application/json")

    def _allowed(self) -> bool:
        """Block other websites from reaching this server through the browser."""
        port = self.server.server_address[1]
        hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
        origin = self.headers.get("Origin")
        ok = self.headers.get("Host") in hosts and (
            origin is None or origin in {f"http://{h}" for h in hosts})
        if not ok:
            self._json({"error": "Forbidden"}, 403)
        return ok

    def do_GET(self) -> None:
        if not self._allowed():
            return
        url = urlparse(self.path)
        files = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                 "/style.css": ("style.css", "text/css")}
        if url.path in files:
            name, kind = files[url.path]
            self._send(200, (ROOT / "static" / name).read_bytes(), f"{kind}; charset=utf-8")
        elif url.path == "/api/dashboard":
            q = parse_qs(url.query)
            self._guard(lambda: self._json(self.app.dashboard(
                q.get("start", [None])[0], q.get("end", [None])[0])))
        else:
            self._json({"error": "Not found"}, 404)

    def do_POST(self) -> None:
        if not self._allowed():
            return
        if self.headers.get_content_type() != "application/json":
            return self._json({"error": "JSON required"}, 415)
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._json({"error": "Content-Length required"}, 411)
        if not 0 <= length <= MAX_BODY:
            return self._json({"error": "File is larger than 5 MB"}, 413)
        try:
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json({"error": "Invalid JSON"}, 400)
        route = {"/api/upload": self._upload, "/api/draft": self._draft,
                 "/api/chat": self._chat}.get(self.path)
        if not route:
            return self._json({"error": "Not found"}, 404)
        self._guard(lambda: route(body))

    def _guard(self, fn) -> None:
        try:
            fn()
        except DataError as exc:
            self._json({"error": str(exc)}, 400)

    def _busy(self) -> None:
        self._json({"error": "The agent is still answering. Try again when it finishes."}, 409)

    def _upload(self, body: dict) -> None:
        if not self.app.chat_lock.acquire(blocking=False):
            return self._busy()
        try:
            self.app.load(str(body.get("text", "")), str(body.get("name", "upload.csv"))[:120])
        finally:
            self.app.chat_lock.release()
        self._json({"ok": True})

    def _draft(self, body: dict) -> None:
        self._json(self.app.workspace.decide(str(body.get("id")), str(body.get("decision"))))

    def _chat(self, body: dict) -> None:
        question = str(body.get("question", "")).strip()[:4000]
        if not question:
            raise DataError("Ask a question")
        status = self.app.ai_status()
        if not status["ready"]:
            raise DataError(status["reason"])
        if not self.app.chat_lock.acquire(blocking=False):
            return self._busy()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            connected = True
            for event in self._safe_chat(question):
                if not connected:
                    continue  # keep draining so the session is not left waiting on a tool
                try:
                    self.wfile.write(json.dumps(event).encode() + b"\n")
                    self.wfile.flush()
                except OSError:
                    connected = False
        finally:
            self.app.chat_lock.release()

    def _safe_chat(self, question: str):
        try:
            yield from self.app.chat(question)
        except Exception as exc:  # headers are already sent, so report it in the stream
            self.app.session = None
            self.app.workspace.audit("chat_failed", error=repr(exc))
            yield {"kind": "error", "text": f"Could not reach the agent ({type(exc).__name__}). "
                                            "Check your API key and run setup_agent.py."}


def make_server(app: App, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": app})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    server = make_server(App(), port)
    print(f"Budget variance agent: http://localhost:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
