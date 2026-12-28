"""Finds out how much the system can take.

    python -m loadtest speed      how many payments a second can it check?
    python -m loadtest viewers    how many people can watch at once?
    python -m loadtest crashes    is anything lost or counted twice if it keeps being killed?

Results are saved for the website's scorecard with --save.
"""
import argparse
import asyncio
import json
import os
import platform
import random
import resource
import statistics
import subprocess
import time
from datetime import date
from pathlib import Path

from app import stream

from .lab import BACKEND, Viewer, lab

RESULTS = BACKEND.parent / "frontend" / "data" / "loadtest.json"
KEEPS_UP = 2.0  # seconds. Slower than this and the dashboard no longer feels live.


async def speed(args) -> dict:
    """Send payments faster and faster until the checker falls behind."""
    steps = []
    for rate in args.rates:
        async with lab(args.distance, args.code) as test:
            await test.send(rate, args.seconds)
            await asyncio.sleep(0.5 + args.seconds * 0.4)  # Payouts take a while to build up.
            waits, start = [], asyncio.get_running_loop().time()
            while asyncio.get_running_loop().time() - start < args.seconds * 0.6:
                waits.append(await test.waiting())
                await asyncio.sleep(0.03)
        cuts = statistics.quantiles(waits, n=100)
        steps.append({"payments_per_second": rate, "typical_wait": round(cuts[49], 2),
                      "wait_95": round(cuts[94], 2), "kept_up": cuts[94] < KEEPS_UP})
        print(f"{rate:6} payments/s: waits {cuts[49]:.2f} s, 95% under {cuts[94]:.2f} s"
              f"{'' if steps[-1]['kept_up'] else '   falling behind'}", flush=True)
        if cuts[94] > 1.5 * KEEPS_UP:
            break  # Far beyond the limit. Going faster would only show the same.
    limit = next((i for i, s in enumerate(steps) if not s["kept_up"]), len(steps))
    return {"steps": steps, "highest": steps[limit - 1]["payments_per_second"] if limit else 0}


async def viewers(args) -> dict:
    """Open more and more dashboards at the same time."""
    steps = []
    for count in args.counts:
        async with lab(args.distance, args.code) as test:
            await test.send(1, 20)
            crowd = [Viewer(test.server.port) for _ in range(count)]
            tasks = []
            for i in range(0, count, 50):  # A crowd arrives over a moment, not all at once.
                tasks += [asyncio.create_task(v.watch()) for v in crowd[i:i + 50]]
                await asyncio.sleep(0.05)
            await asyncio.sleep(2)
            before = [(v.updates, v.bytes) for v in crowd]
            cpu = test.server.cpu_seconds()
            await asyncio.sleep(args.seconds)
            cpu = test.server.cpu_seconds() - cpu
            updates = [(v.updates - u) / args.seconds for v, (u, _) in zip(crowd, before)]
            sent = sum(v.bytes - b for v, (_, b) in zip(crowd, before))
            memory = test.server.memory_mb()
            for task in tasks:
                task.cancel()
        steps.append({"viewers": count, "updates_per_second": round(statistics.median(updates), 2),
                      "slowest": round(min(updates), 2), "cpu_percent": round(100 * cpu / args.seconds, 1),
                      "memory_mb": round(memory),
                      "mb_per_viewer_hour": round(sent / count / args.seconds * 3600 / 1e6, 2)})
        print("{viewers:6} viewers: {updates_per_second} updates/s each (slowest {slowest}), "
              "{cpu_percent}% of one CPU, {memory_mb} MB of memory, "
              "{mb_per_viewer_hour} MB per viewer per hour".format(**steps[-1]), flush=True)
    return {"steps": steps}


async def crashes(args) -> dict:
    """Pull the plug again and again under load, then check that everything counted once."""
    async with lab(args.distance, args.code) as test:
        events, while_saving = await test.send(args.rate, args.kills * 1.2), 0
        for _ in range(args.kills):
            await asyncio.sleep(random.uniform(0.3, 1.2))
            # Wait for the worst moment: changes written, but not saved yet.
            deadline, saving = time.monotonic() + 3, {"n": 0}
            while not saving["n"] and time.monotonic() < deadline:
                saving = await test.one(
                    """SELECT count(*) AS n FROM pg_stat_activity
                       WHERE backend_xid IS NOT NULL AND pid <> pg_backend_pid()""")
            test.server.kill()
            while_saving += saving["n"] > 0
            await test.server.start()
        done, waited = {"n": 1}, 0
        while (done["n"] or await test.waiting() > 1) and (waited := waited + 1) < 600:
            await asyncio.sleep(0.1)
            done = await test.one("SELECT count(*) AS n FROM scheduled_events WHERE event_id LIKE 'load%%'")
        await asyncio.sleep(1)
        found = await test.one(
            """SELECT (SELECT count(*) FROM events WHERE event_id LIKE 'load%%') AS arrived,
                      (SELECT count(*) FROM events e WHERE type = ANY(%s) AND NOT EXISTS (
                         SELECT FROM journal_entries j WHERE j.event_id = e.event_id)) AS not_booked,
                      (SELECT count(*) - count(DISTINCT event_id) FROM journal_entries) AS booked_twice,
                      (SELECT COALESCE(sum(amount_cents), 0)::bigint FROM postings) AS out_of_balance,
                      (SELECT count(*) FROM payments WHERE order_id = ANY(%s)
                                                       AND status = 'matched') AS agreed,
                      (SELECT count(*) FROM payments WHERE order_id = ANY(%s)
                                                       AND status = 'exception') AS caught""",
            [stream.CAPTURED, stream.SETTLED, stream.UNMATCHED_CREDIT], test.healthy, test.broken)
    result = {"kills": args.kills, "while_saving": while_saving, "events": events,
              "lost": events - found["arrived"] + found["not_booked"],
              "counted_twice": found["booked_twice"], "out_of_balance_cents": found["out_of_balance"],
              "wrong_verdicts": len(test.healthy) - found["agreed"] + len(test.broken) - found["caught"]}
    print("{kills} kills under load, {while_saving} of them in the middle of saving. {events} events: "
          "{lost} lost, {counted_twice} counted twice, {wrong_verdicts} wrong verdicts, "
          "books off by {out_of_balance_cents} cents.".format(**result))
    return result


def computer() -> str:
    """The processor's name, for the scorecard."""
    try:
        return "a laptop with an " + subprocess.check_output(
            ["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip() + " chip"
    except (OSError, subprocess.CalledProcessError):
        return f"a {platform.machine()} computer with {os.cpu_count()} processors"


def main() -> None:
    parser = argparse.ArgumentParser(prog="loadtest", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("test", choices=["speed", "viewers", "crashes"])
    parser.add_argument("--distance", type=float, default=1, help="ms from server to database")
    parser.add_argument("--code", type=Path, default=BACKEND, help="another version's backend folder")
    parser.add_argument("--rates", type=lambda s: [int(n) for n in s.split(",")],
                        default=[10, 30, 100, 300, 1000, 2000, 2500, 3500])
    parser.add_argument("--counts", type=lambda s: [int(n) for n in s.split(",")],
                        default=[100, 1000])
    parser.add_argument("--seconds", type=float, default=9, help="length of each step")
    parser.add_argument("--rate", type=int, default=300, help="payments a second while crashing")
    parser.add_argument("--kills", type=int, default=20)
    parser.add_argument("--save", metavar="NAME", help="store the result under this name")
    args = parser.parse_args()

    _, most = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(10_000, most), most))
    result = asyncio.run({"speed": speed, "viewers": viewers, "crashes": crashes}[args.test](args))
    if args.save:
        saved = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
        saved[args.save] = {"date": str(date.today()), "computer": computer(),
                            "database_ms_away": args.distance, **result}
        RESULTS.parent.mkdir(exist_ok=True)
        RESULTS.write_text(json.dumps(saved, indent=1) + "\n")


if __name__ == "__main__":
    main()
