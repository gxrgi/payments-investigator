"""A private copy of the system to put under pressure: real server, real Postgres."""
import asyncio
import os
import random
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pgserver
import psutil
import psycopg
from psycopg.rows import dict_row

from app import config, db, faults, simulator, stream

BACKEND = Path(__file__).parent.parent

# How long the oldest event has been waiting to be checked, as seen from outside the server.
WAITING = f"""
    SELECT COALESCE(EXTRACT(EPOCH FROM GREATEST(
        now() - (SELECT min(due_at) FROM scheduled_events WHERE due_at <= now()),
        now() - (SELECT min(occurred_at) FROM events WHERE seq > COALESCE(
            (SELECT last_seq FROM consumer_offsets WHERE consumer = '{stream.CONSUMER}'), 0)))),
        0)::float AS seconds"""


class Distance:
    """Sits between the server and Postgres, and makes every trip take a little longer.
    On one computer the database answers at once, which hides what happens in production."""

    def __init__(self, socket_dir: str, seconds: float) -> None:
        self.path, self.seconds = f"{socket_dir}/.s.PGSQL.5432", seconds

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._connect, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _connect(self, reader, writer) -> None:
        try:
            db_reader, db_writer = await asyncio.open_unix_connection(self.path)
        except OSError:
            return writer.close()

        async def pump(source, target, delay):
            try:
                while data := await source.read(262_144):
                    if delay:
                        await asyncio.sleep(delay)
                    target.write(data)
                    await target.drain()
            except OSError:
                pass
            finally:
                target.close()
        await asyncio.gather(pump(reader, db_writer, self.seconds), pump(db_reader, writer, 0))


class Server:
    def __init__(self, database_url: str, code: Path) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.code = code
        self.env = {**os.environ, "DATABASE_URL": database_url, "STRIPE_SECRET_KEY": "",
                    "GROQ_API_KEY": "", "OTEL_EXPORTER_OTLP_ENDPOINT": "",
                    "MAX_PAYMENTS": "1000000"}

    async def start(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(self.port),
             "--log-level", "error"], cwd=self.code, env=self.env)
        for _ in range(200):
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", self.port)
                writer.close()
                return
            except OSError:
                await asyncio.sleep(0.05)
        raise RuntimeError("the server did not start")

    def kill(self) -> None:
        """No warning and no clean-up, like a power cut."""
        self.process.send_signal(signal.SIGKILL)
        self.process.wait()

    def cpu_seconds(self) -> float:
        used = psutil.Process(self.process.pid).cpu_times()
        return used.user + used.system

    def memory_mb(self) -> float:
        return psutil.Process(self.process.pid).memory_info().rss / 1e6


class Viewer:
    """One open dashboard. Counts updates without unpacking them, so thousands fit here."""

    def __init__(self, port: int) -> None:
        self.port, self.updates, self.bytes, self.arrivals = port, 0, 0, []

    async def watch(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write(b"GET /api/stream HTTP/1.1\r\nHost: test\r\nAccept-Encoding: gzip\r\n\r\n")
            await reader.readuntil(b"\r\n\r\n")
            while size := int(await reader.readuntil(b"\r\n"), 16):
                await reader.readexactly(size + 2)
                self.bytes += size
                if size > 10:  # Shorter is only the start of the stream.
                    self.updates += 1
                    self.arrivals.append(time.monotonic())
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def keep_watching(self) -> None:
        """Come back whenever the server does, like the browser."""
        while True:
            try:
                await self.watch()
            except OSError:
                pass
            await asyncio.sleep(0.1)


class Lab:
    def __init__(self, conn: psycopg.AsyncConnection, server: Server) -> None:
        self.conn, self.server = conn, server
        self.healthy: list[str] = []  # payments that should end up agreeing
        self.broken: list[str] = []

    async def one(self, sql: str, *params) -> dict:
        return await (await self.conn.execute(sql, params)).fetchone()

    async def send(self, rate: float, seconds: float) -> int:
        """Schedule `rate` payments a second in the outside world, faults included. They
        happen on time whether or not the server keeps up. Returns how many events."""
        start = datetime.now(timezone.utc) + timedelta(seconds=0.5)
        rows = []
        for i in range(round(rate * seconds)):
            roll = random.random()
            cause = random.choice(faults.CAUSES) if roll < config.BACKGROUND_FAULT_RATE else None
            late = cause is None and roll > 1 - config.LATE_SETTLEMENT_RATE
            order_id, begins = f"ord_{random.getrandbits(48):012x}", start + timedelta(seconds=i / rate)
            (self.broken if cause else self.healthy).append(order_id)
            rows += [{"event_id": f"load_{random.getrandbits(48):012x}", "type": type_,
                      "order_id": reference, "payload": data,
                      "due_at": begins + timedelta(seconds=after)}
                     for after, type_, reference, data in simulator.plan(
                         order_id, random.randint(800, 25_000), cause, late,
                         cause is not None and simulator.hide_clue())]
        await db.write(self.conn, "scheduled_events",
                       "event_id, type, order_id, payload, due_at", rows)
        return len(rows)

    async def waiting(self) -> float:
        return (await self.one(WAITING))["seconds"]


@asynccontextmanager
async def lab(distance_ms: float, code: Path = BACKEND):
    with tempfile.TemporaryDirectory() as folder:
        postgres = pgserver.get_server(folder)
        try:
            port = await Distance(folder, distance_ms / 1000).start()
            server = Server(f"postgresql://postgres@127.0.0.1:{port}/postgres", code)
            await server.start()
            viewer = asyncio.create_task(Viewer(server.port).keep_watching())
            try:
                async with await psycopg.AsyncConnection.connect(
                        postgres.get_uri(), row_factory=dict_row, autocommit=True) as conn:
                    # Someone is watching, so the server sets up its tables and gets going.
                    while not (await (await conn.execute(
                            "SELECT to_regclass('ai_requests') AS last_table")).fetchone())["last_table"]:
                        await asyncio.sleep(0.05)
                    yield Lab(conn, server)
            finally:
                viewer.cancel()
                server.kill()
        finally:
            postgres.cleanup()
