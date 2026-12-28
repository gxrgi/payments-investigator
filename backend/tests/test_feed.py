"""Everyone shares one compressed stream, so joining late or falling behind must not garble it."""
import asyncio
import json
import zlib

import pytest

from app.feed import LONGEST_RUN, Feed


class Viewer:
    """Reads the feed the way a browser does."""

    def __init__(self, feed):
        self.chunks, self.gzip, self.bytes = feed.watch(), zlib.decompressobj(wbits=31), 0

    async def read(self):
        """The updates in the next chunk."""
        chunk = await asyncio.wait_for(anext(self.chunks), 1)
        self.bytes += len(chunk)
        text = self.gzip.decompress(chunk).decode()
        return [json.loads(m.removeprefix("data: ")) for m in text.split("\n\n") if m]


async def join(feed):
    viewer = Viewer(feed)
    assert await viewer.read() == []  # The gzip header, so the browser knows we are here.
    return viewer


async def publish(feed, *numbers):
    for n in numbers:
        await feed.publish({"n": n})


def numbers(updates):
    return [u["n"] for u in updates]


def test_every_viewer_gets_every_update_whenever_they_join():
    async def go():
        feed = Feed()
        first = await join(feed)
        await publish(feed, 1, 2)
        seen = await first.read()
        second = await join(feed)
        await publish(feed, 3)
        seen += await first.read()
        await publish(feed, 4)
        return numbers(seen + await first.read()), numbers(await second.read())
    assert asyncio.run(go()) == ([1, 2, 3, 4], [3, 4])


def test_a_slow_viewer_can_still_read_after_missing_a_fresh_start():
    async def go():
        feed = Feed()
        slow = await join(feed)
        await publish(feed, 1)
        seen = await slow.read()
        await publish(feed, 2)  # Not read in time.
        await join(feed)
        await publish(feed, 3, 4)
        return numbers(seen + await slow.read())
    assert asyncio.run(go()) == [1, 3, 4]


def test_a_very_slow_viewer_skips_ahead_and_memory_stays_bounded():
    async def go():
        feed = Feed()
        slow = await join(feed)
        await publish(feed, *range(3 * LONGEST_RUN + 5))
        assert len(feed._run) <= LONGEST_RUN
        return numbers(await slow.read())
    assert asyncio.run(go()) == list(range(3 * LONGEST_RUN, 3 * LONGEST_RUN + 5))


def test_similar_updates_shrink_to_almost_nothing():
    async def go():
        feed = Feed()
        viewer = await join(feed)
        rows = [{"order_id": f"ord_{i * 7919:08x}", "cents": i * 997} for i in range(200)]
        for n in range(100):
            await feed.publish({"n": n, "rows": rows})
            await viewer.read()
        return viewer.bytes, 100 * len(json.dumps(rows))
    sent, plain = asyncio.run(go())
    assert sent < plain * 0.05


def test_the_server_rests_when_the_last_viewer_leaves():
    async def go():
        feed = Feed()
        one, two = await join(feed), await join(feed)
        await one.chunks.aclose()
        still_watched = feed.watched.is_set()
        await two.chunks.aclose()
        return still_watched, feed.watched.is_set(), feed.viewers
    assert asyncio.run(go()) == (True, False, 0)


@pytest.mark.parametrize("tool", ["gzip", "browser"])
def test_the_stream_is_real_gzip(tool):
    """Our own reader could share a mistake with our writer, so check with independent ones."""
    import gzip
    import io

    import httpx

    async def go():
        feed = Feed()
        viewer = feed.watch()
        data = await anext(viewer)
        await publish(feed, 1, 2)
        return data + await anext(viewer)
    data = asyncio.run(go())
    if tool == "gzip":
        # A live stream never ends, so stop where the data does.
        assert gzip.GzipFile(fileobj=io.BytesIO(data)).read1().startswith(b'data: {"n": 1}')
    else:
        reply = httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=data)
        assert reply.text == 'data: {"n": 1}\n\ndata: {"n": 2}\n\n'
