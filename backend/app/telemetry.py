"""How the system is doing: numbers and traces, sent to Grafana Cloud when an address is set.

The rest of the code uses only OpenTelemetry's small interface, which does nothing until
`start` runs. Nothing about visitors is included, not even their network addresses.
"""
import json
import os
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from statistics import quantiles

from opentelemetry import metrics, trace

from . import config
from .feed import Feed

tracer = trace.get_tracer("payments")
_meter = metrics.get_meter("payments")
_SECONDS = [0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60]

event_wait = _meter.create_histogram(
    "payments.event.wait", "s", "From the moment something happened until it was checked",
    explicit_bucket_boundaries_advisory=_SECONDS)
step_time = _meter.create_histogram(
    "payments.step.duration", "s", "How long each step of an update takes",
    explicit_bucket_boundaries_advisory=_SECONDS)
failures = _meter.create_counter(
    "payments.failures", "{failure}", "Steps that went wrong and were tried again")
ai_time = _meter.create_histogram(
    "payments.ai.duration", "s", "How long the AI took over one case, by how it ended",
    explicit_bucket_boundaries_advisory=_SECONDS)
ai_tokens = _meter.create_counter("payments.ai.tokens", "{token}", "Tokens the AI used")

# Updates never stop, so one trace in 50 is plenty. Everything a visitor causes is kept.
KEEP_UPDATES = 0.02


@contextmanager
def step(name: str) -> Iterator[trace.Span]:
    """Time one step, both as part of a trace and as a number."""
    started = time.perf_counter()
    with tracer.start_as_current_span(name) as span:
        yield span
    step_time.record(time.perf_counter() - started, {"step": name})


class Waits:
    """How long the latest events waited, for the public scorecard."""

    def __init__(self) -> None:
        self.latest: deque[float] = deque(maxlen=1000)

    def add(self, seconds: float) -> None:
        self.latest.append(seconds)
        event_wait.record(seconds)

    def summary(self) -> dict | None:
        if len(self.latest) < 100:
            return None
        cuts = quantiles(self.latest, n=100)
        return {"events": len(self.latest), "typical": round(cuts[49], 3), "most": round(cuts[94], 3)}


def start(feed: Feed) -> None:
    """Begin sending. Loading the library is slow, so do this once visitors have their data."""
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    from opentelemetry.exporter.otlp.proto.http import Compression
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({
        "service.name": "payments-investigator", "service.version": config.VERSION,
        "service.instance.id": uuid.uuid4().hex})
    traces = TracerProvider(resource=resource, sampler=sampler())
    traces.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(compression=Compression.Gzip)))
    trace.set_tracer_provider(traces)
    metrics.set_meter_provider(MeterProvider(
        [PeriodicExportingMetricReader(OTLPMetricExporter(compression=Compression.Gzip))],
        resource=resource))
    report(feed)


def sampler():
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased, Sampler, TraceIdRatioBased
    few = TraceIdRatioBased(KEEP_UPDATES)

    class FewUpdates(Sampler):
        def should_sample(self, parent_context, trace_id, name, *args, **kwargs):
            chosen = few if name in ("update", "stripe") else ALWAYS_ON
            return chosen.should_sample(parent_context, trace_id, name, *args, **kwargs)

        def get_description(self) -> str:
            return "FewUpdates"
    return ParentBased(FewUpdates())


def report(feed: Feed) -> None:
    """Numbers that something else already keeps, read once a minute. Units in braces only
    say what is being counted."""
    def watch(name: str, unit: str, description: str, read: Callable[[], float | None],
              create=_meter.create_observable_gauge) -> None:
        def observe(_):
            value = read()
            return [] if value is None else [metrics.Observation(value)]
        create(name, [observe], unit, description)

    def shown(pick: Callable[[dict], float | None]) -> Callable[[], float | None]:
        return lambda: pick(json.loads(feed.latest)) if feed.latest else None

    total = _meter.create_observable_counter
    watch("payments.viewers", "{dashboard}", "Dashboards open right now", lambda: feed.viewers)
    watch("payments.mismatches.open", "{mismatch}", "Mismatches nobody has resolved",
          shown(lambda d: d["open"]["n"]))
    watch("payments.books.imbalance", "{cent}", "Cents by which the books don't add up. Must be 0",
          shown(lambda d: d["ledger_sum_cents"]))
    watch("payments.ai.cases_left", "{case}", "Cases the free AI plan still allows today",
          shown(lambda d: d["ai"] and d["ai"]["cases_left"]))
    watch("process.network.sent", "By", "Everything sent out. Render allows 5 GB a month",
          bytes_sent, total)
    watch("process.cpu.time", "s", "CPU time used", time.process_time, total)
    watch("process.memory.usage", "By", "Memory in use", memory)


def bytes_sent(table: Path = Path("/proc/net/dev")) -> int | None:
    """Counted by Linux itself, so it includes the database, Stripe, the AI and Grafana."""
    try:
        devices = [line.split(":") for line in table.read_text().splitlines()[2:]]
    except OSError:
        return None
    return sum(int(counts.split()[8]) for name, counts in devices if name.strip() != "lo")


def memory(table: Path = Path("/proc/self/statm")) -> int | None:
    try:
        return int(table.read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except OSError:
        return None
