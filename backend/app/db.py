from pathlib import Path

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


def make_pool(url: str) -> AsyncConnectionPool:
    # check: a sleeping free-tier database drops idle connections, so test one
    # before handing it out.
    return AsyncConnectionPool(
        url, min_size=0, max_size=4, open=False, max_idle=60,
        check=AsyncConnectionPool.check_connection,
        kwargs={"row_factory": dict_row, "autocommit": True})


async def migrate(conn: AsyncConnection) -> None:
    await conn.execute(SCHEMA)


async def clear_demo_data(conn: AsyncConnection) -> None:
    # Keeps past investigations, and the AI requests that the daily limit is counted from.
    await conn.execute(
        """TRUNCATE events, consumer_offsets, journal_entries, postings, payments,
                    exceptions, records, scheduled_events, injected_faults, stripe_orders""")
