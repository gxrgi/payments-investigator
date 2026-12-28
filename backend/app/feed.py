"""The live feed: one compressed stream, shared by everyone watching.

An update looks almost the same as the one before it, so a compressor that remembers the last
few makes it about 98% smaller. Nobody can start reading such a stream in the middle, so each
newcomer asks for a fresh start, like a key frame in a video.
"""
import asyncio
import json
import zlib
from collections.abc import AsyncIterator

# How a gzip file begins. What follows comes from the shared compressor.
GZIP_HEADER = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff"
# A viewer further behind than this skips to the newest fresh start.
LONGEST_RUN = 240


class Feed:
    def __init__(self) -> None:
        self.viewers = 0
        self.watched = asyncio.Event()
        self.latest: str | None = None
        self.sent_bytes = 0
        self._version = 0
        self._news = asyncio.Condition()
        self._run: list[bytes] = []  # compressed updates since the last fresh start
        self._fresh_start = True

    async def publish(self, data: dict) -> None:
        self.latest = json.dumps(data, default=str)
        if self._fresh_start or len(self._run) == LONGEST_RUN:
            self._zip = zlib.compressobj(wbits=-zlib.MAX_WBITS)
            self._run, self._fresh_start = [], False
        self._run.append(self._zip.compress(f"data: {self.latest}\n\n".encode())
                         + self._zip.flush(zlib.Z_SYNC_FLUSH))
        self._version += 1
        async with self._news:
            self._news.notify_all()

    async def watch(self) -> AsyncIterator[bytes]:
        self.viewers += 1
        self.watched.set()
        seen, self._fresh_start = self._version, True
        try:
            yield GZIP_HEADER
            while True:
                async with self._news:
                    await self._news.wait_for(lambda: self._version > seen)
                # Someone who missed more than the whole run just begins at its start.
                update = b"".join(self._run[seen - self._version:])
                seen = self._version
                self.sent_bytes += len(update)
                yield update
        finally:
            self.viewers -= 1
            if self.viewers == 0:
                self.watched.clear()
