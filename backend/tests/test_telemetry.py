"""Runs the real monitoring library against a stand-in for Grafana that keeps what it is sent."""
import gzip
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from app import telemetry
from app.feed import Feed

BACKEND = Path(__file__).parent.parent

# A separate process, because OpenTelemetry can be switched on only once per process.
PROGRAM = """
import asyncio
from app import telemetry
from app.feed import Feed

async def go():
    feed = Feed()
    await feed.publish({"open": {"n": 7}, "ledger_sum_cents": 0, "ai": {"cases_left": 12}})
    telemetry.start(feed)
    telemetry.event_wait.record(0.2)
    for _ in range(300):
        with telemetry.step("update"), telemetry.step("check"):
            pass
    with telemetry.tracer.start_as_current_span("investigation"), \\
         telemetry.tracer.start_as_current_span("chat model"):
        pass

asyncio.run(go())
"""


@pytest.fixture(scope="module")
def sent():
    """Everything the program sent, as {path: [decoded message]}."""
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    kinds = {"/v1/metrics": ExportMetricsServiceRequest, "/v1/traces": ExportTraceServiceRequest}
    received = {path: [] for path in kinds}

    class Grafana(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.headers["Authorization"] == "Basic abc="
            body = gzip.decompress(self.rfile.read(int(self.headers["Content-Length"])))
            received[self.path].append(kinds[self.path].FromString(body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Grafana)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
           "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic%20abc=", "RENDER_GIT_COMMIT": "abc1234def"}
    subprocess.run([sys.executable, "-c", PROGRAM], cwd=BACKEND, env=env, check=True, timeout=30)
    server.shutdown()
    return received


def test_numbers_arrive_with_the_version_that_sent_them(sent):
    resource = sent["/v1/metrics"][-1].resource_metrics[0]
    about = {a.key: a.value.string_value for a in resource.resource.attributes}
    assert about["service.name"] == "payments-investigator" and about["service.version"] == "abc1234"
    found = {m.name: m for scope in resource.scope_metrics for m in scope.metrics}
    assert found["payments.event.wait"].histogram.data_points[0].count == 1
    steps = {p.attributes[0].value.string_value: p.count
             for p in found["payments.step.duration"].histogram.data_points}
    assert steps == {"update": 300, "check": 300}
    assert found["payments.mismatches.open"].gauge.data_points[0].as_int == 7
    assert found["payments.books.imbalance"].gauge.data_points[0].as_int == 0
    assert found["payments.ai.cases_left"].gauge.data_points[0].as_int == 12
    if sys.platform == "linux":  # like the real server
        assert found["process.network.sent"].sum.data_points[0].as_int > 0
        assert found["process.memory.usage"].gauge.data_points[0].as_int > 10_000_000


def test_every_investigation_is_traced_but_only_a_few_updates(sent):
    names = [span.name for message in sent["/v1/traces"] for resource in message.resource_spans
             for scope in resource.scope_spans for span in scope.spans]
    assert names.count("investigation") == names.count("chat model") == 1
    assert names.count("update") == names.count("check") < 30


def test_nothing_is_sent_without_an_address(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    before = set(threading.enumerate())
    telemetry.start(Feed())
    assert set(threading.enumerate()) == before


def test_waits_are_summed_up_once_there_are_enough():
    waits = telemetry.Waits()
    for i in range(99):
        waits.add(i / 100)
    assert waits.summary() is None
    waits.add(0.99)
    assert waits.summary() == {"events": 100, "typical": pytest.approx(0.495, abs=0.001),
                               "most": pytest.approx(0.95, abs=0.001)}


def test_data_sent_is_read_from_linux(tmp_path):
    table = tmp_path / "dev"
    table.write_text(
        "Inter-|   Receive                                                |  Transmit\n"
        " face |bytes packets errs drop fifo frame compressed multicast|bytes packets errs drop\n"
        "    lo: 900 1 0 0 0 0 0 0 900 1 0 0 0 0 0 0\n"
        "  eth0:5000 9 0 0 0 0 0 0 1200 4 0 0 0 0 0 0\n"
        "  eth1: 100 1 0 0 0 0 0 0 34 1 0 0 0 0 0 0\n")
    assert telemetry.bytes_sent(table) == 1234
    assert telemetry.bytes_sent(tmp_path / "missing") is None
