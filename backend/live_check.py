"""Uses the live site the way a visitor would, and fails loudly if something is wrong.

    python live_check.py                      # GitHub runs this once a day
    python live_check.py --version 22f4e7e    # after an update: also wait for this version

It wakes the server, checks the books, breaks a payment, waits for it to be caught and asks the
AI why it happened. It never approves the fix, because that is a person's job.
"""
import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpx

SERVER = "https://payments-investigator-api.onrender.com"
WEBSITE = "https://payments-investigator.vercel.app"


class Problem(Exception):
    """What a visitor would have noticed."""


class LiveSite:
    def __init__(self, server: str, website: str) -> None:
        self.server, self.website = server, website
        self.http = httpx.Client(timeout=httpx.Timeout(10, read=90), follow_redirects=True)

    def wake(self, version: str | None, patience: float) -> tuple[float, str]:
        """Wait until the server answers, with the right version if one is asked for."""
        started, seen = time.monotonic(), "nothing"
        while time.monotonic() - started < patience:
            try:
                reply = self.http.get(f"{self.server}/health")
                seen = reply.json().get("version", "an old version") if reply.is_success else reply.status_code
                if reply.is_success and (not version or seen == version[:7]):
                    return time.monotonic() - started, seen
            except (httpx.HTTPError, ValueError) as e:
                seen = type(e).__name__
            time.sleep(3)
        raise Problem(f"The server was not ready after {patience:.0f} s. Last answer: {seen}.")

    @contextmanager
    def dashboard(self) -> Iterator[None]:
        """Keep the live feed open for the whole visit, like a browser does. The server sleeps
        when nobody is watching, and then it refuses to break a payment."""
        with self.http.stream("GET", f"{self.server}/api/stream") as reply:
            if not reply.is_success:
                raise Problem(f"The live feed answered {reply.status_code}.")
            self.updates = (json.loads(line[6:]) for line in reply.iter_lines()
                            if line.startswith("data: "))
            yield

    def wait_for(self, what: str, patience: float, find: Callable[[dict], object]):
        """Watch the live feed until `find` returns something."""
        deadline = time.monotonic() + patience
        for update in self.updates:
            if update["ledger_sum_cents"]:
                raise Problem(f"The books are off by {update['ledger_sum_cents']} cents.")
            if found := find(update):
                return found
            if time.monotonic() > deadline:
                break
        raise Problem(f"{what} did not happen within {patience:.0f} s.")

    def post(self, path: str, data: dict) -> dict:
        reply = self.http.post(self.server + path, json=data)
        if not reply.is_success:
            raise Problem(f"{path} answered {reply.status_code}: {reply.text[:200]}")
        return reply.json()


def check(site: LiveSite, version: str | None, say: Callable[[str], None]) -> None:
    for page in ("", "/scorecard", "/video"):
        reply = site.http.get(site.website + page)
        if not reply.is_success or "Payments investigator" not in reply.text:
            raise Problem(f"The website's page {page or '/'} did not load ({reply.status_code}).")
    say("Website: every page loads.")

    seconds, running = site.wake(version, 900 if version else 180)
    say(f"Server: awake after {seconds:.0f} s, running version {running}.")
    with site.dashboard():
        break_a_payment(site, say)


def break_a_payment(site: LiveSite, say: Callable[[str], None]) -> None:
    first = site.wait_for("The first update", 60, lambda u: u)
    say(f"Live feed: {first['events']:,} events, books balanced.")

    started = time.monotonic()
    order = site.post("/api/faults", {"kind": "surprise"})["order_id"]
    caught = site.wait_for("Catching the broken payment", 45, lambda u: next(
        (e for e in u["exceptions"] if e["order_id"] == order), None))
    say(f"Broke payment {order}: caught as {caught['kind'].replace('_', ' ')} "
        f"after {time.monotonic() - started:.1f} s.")

    if not first.get("ai") or first["ai"]["cases_left"] < 3:
        say("AI: skipped, to leave today's free allowance to visitors.")
        return
    started = time.monotonic()
    site.post("/api/investigations", {"order_id": order})
    found = site.wait_for("The AI's answer", 120, lambda u: next(
        (i for i in u["investigations"]
         if i["order_id"] == order and i["status"] in ("done", "failed")), None))
    if found["status"] == "failed":
        raise Problem(f"The AI could not finish: {found['error']}")
    say(f"AI: answered {found['finding']['cause'].replace('_', ' ')} "
        f"in {time.monotonic() - started:.1f} s. Records shown: {len(found['finding']['evidence'])}.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", help="the commit that should be running")
    parser.add_argument("--server", default=SERVER)
    parser.add_argument("--website", default=WEBSITE)
    args = parser.parse_args()
    lines = []

    def say(line: str) -> None:
        lines.append(line)
        print(line, flush=True)
    try:
        check(LiveSite(args.server, args.website), args.version, say)
        say("Everything works.")
        return 0
    except (Problem, httpx.HTTPError) as e:
        say(f"PROBLEM: {e or type(e).__name__}")
        return 1
    finally:
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a") as f:
                f.write("### Live check\n" + "".join(f"- {line}\n" for line in lines))


if __name__ == "__main__":
    sys.exit(main())
