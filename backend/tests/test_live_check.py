"""The daily check must pass on a healthy site and fail loudly on a broken one."""
import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import uvicorn

import live_check
from app import faults, main, simulator
from tests.test_api import script  # noqa: F401
from tests.test_investigator import PROCESSOR, answer
from tests.test_pipeline import run, url  # noqa: F401

ORDER = "ord_1"
MISMATCH = {"order_id": ORDER, "kind": "wrong_fee"}
FOUND = {"order_id": ORDER, "status": "done",
         "finding": {"cause": "fee_overcharged", "evidence": [{"id": "R1"}]}}


def update(**changes):
    return {"events": 10, "ledger_sum_cents": 0, "exceptions": [], "investigations": [],
            "ai": {"cases_left": 9}} | changes


class Site:
    """A stand-in for the website and the server. Tests change what it says."""
    version, page, asked = "abc1234", "<title>Payments investigator</title>", False

    def __init__(self):
        self.updates = [update(exceptions=[MISMATCH], investigations=[FOUND])]


@pytest.fixture
def site():
    state, posts = Site(), []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                self.reply({"ok": True, "version": state.version})
            elif self.path == "/api/stream":
                # One for each thing the check waits for.
                body = "".join(f"data: {json.dumps(u)}\n\n" for u in state.updates * 3)
                self.reply(gzip.compress(body.encode()), "gzip")
            else:
                self.reply(state.page.encode())

        def do_POST(self):
            posts.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.reply({"order_id": ORDER})

        def reply(self, body, encoding=None):
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(200)
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url, state.posts = f"http://127.0.0.1:{server.server_port}", posts
    yield state
    server.shutdown()


def visit(site, version=None):
    lines = []
    live_check.check(live_check.LiveSite(site.url, site.url), version, lines.append)
    return "\n".join(lines)


def test_a_healthy_site_passes(site):
    said = visit(site, "abc1234def")
    assert "caught as wrong fee" in said and "AI: answered fee overcharged" in said
    assert [path for path, _ in site.posts] == ["/api/faults", "/api/investigations"]


def test_the_real_server_passes_when_nobody_else_is_watching(site, script, monkeypatch):  # noqa: F811
    """It once failed every time, because it closed the feed before breaking a payment."""
    monkeypatch.setattr(faults, "CAUSES", [faults.CHARGE_RETRIED])
    monkeypatch.setattr(simulator, "hide_clue", lambda: False)
    script.turns = [PROCESSOR, answer(faults.CHARGE_RETRIED, "R2", "R3")]
    server = uvicorn.Server(uvicorn.Config(main.app, port=0, log_level="error",
                                           timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        while not server.started:
            assert thread.is_alive()
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        lines = []
        live_check.check(live_check.LiveSite(f"http://127.0.0.1:{port}", site.url), None, lines.append)
    finally:
        server.should_exit = True
        thread.join()
    assert "caught as duplicate charge" in lines[-2] and "AI: answered charge retried" in lines[-1]


def test_it_never_approves_a_fix(site):
    visit(site)
    assert not any("decision" in path for path, _ in site.posts)


def test_the_ai_is_left_to_visitors_when_little_is_left(site):
    site.updates = [update(exceptions=[MISMATCH], ai={"cases_left": 2})]
    assert "AI: skipped" in visit(site)


@pytest.mark.parametrize("changes, problem", [
    ({"ledger_sum_cents": 5}, "off by 5 cents"),
    ({"exceptions": []}, "Catching the broken payment did not happen"),
    ({"investigations": [{"order_id": ORDER, "status": "failed", "error": "No luck."}]}, "No luck."),
], ids=["books don't balance", "fault not caught", "AI failed"])
def test_problems_are_reported(site, changes, problem):
    site.updates = [update(exceptions=[MISMATCH], investigations=[FOUND]) | changes]
    with pytest.raises(live_check.Problem, match=problem):
        visit(site)


def test_an_old_version_that_keeps_running_is_a_problem(site, monkeypatch):
    monkeypatch.setattr(live_check.time, "sleep", lambda _: None)
    ticks = iter(range(0, 100_000, 100))
    monkeypatch.setattr(live_check.time, "monotonic", lambda: next(ticks))
    with pytest.raises(live_check.Problem, match="not ready.*Last answer: abc1234"):
        visit(site, "fff0000")


def test_a_missing_page_is_a_problem(site):
    site.page = "Not found"
    with pytest.raises(live_check.Problem, match="did not load"):
        visit(site)
