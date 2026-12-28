import json
from functools import partial
from pathlib import Path

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()
_dumps = partial(json.dumps, default=str, separators=(",", ":"))


def make_pool(url: str) -> AsyncConnectionPool:
    # check: a sleeping free-tier database drops idle connections, so test one
    # before handing it out.
    return AsyncConnectionPool(
        url, min_size=0, max_size=4, open=False, max_idle=60,
        check=AsyncConnectionPool.check_connection,
        kwargs={"row_factory": dict_row, "autocommit": True})


async def migrate(conn: AsyncConnection) -> None:
    await conn.execute(SCHEMA)


async def write(conn: AsyncConnection, table: str, columns: str, rows: list[dict],
                on_conflict: str = "") -> None:
    """Insert any number of rows in one trip to the database."""
    if rows:
        names = columns.split(", ")
        await conn.execute(
            f"""INSERT INTO {table} ({columns}) SELECT {columns}
                FROM jsonb_populate_recordset(NULL::{table}, %s) {on_conflict}""",
            (Jsonb([{n: row[n] for n in names} for row in rows], dumps=_dumps),))


async def clear_demo_data(conn: AsyncConnection) -> None:
    # Keeps past investigations, and the AI requests that the daily limit is counted from.
    await conn.execute(
        """TRUNCATE events, consumer_offsets, journal_entries, postings, payments,
                    exceptions, records, scheduled_events, injected_faults, stripe_orders""")
