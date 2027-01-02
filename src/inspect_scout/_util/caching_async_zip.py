"""AsyncZipReader subclass with global central-directory cache."""

from __future__ import annotations

import threading

import anyio
from inspect_ai._util.async_zip import AsyncZipReader, CentralDirectory

_cache: dict[str, CentralDirectory] = {}
# An anyio lock only works within one event loop, and a thread runs one at a time.
_filename_locks: dict[tuple[int, str], anyio.Lock] = {}


class CachingAsyncZipReader(AsyncZipReader):
    """AsyncZipReader with process-wide central-directory cache.

    Multiple reader instances hitting the same file share one parsed
    central directory, avoiding redundant reads (especially for S3).
    """

    async def entries(self) -> CentralDirectory:
        filename = self._filename
        if (cd := _cache.get(filename)) is not None:
            self._central_directory = cd
            return cd

        lock = _filename_locks.setdefault(
            (threading.get_ident(), filename), anyio.Lock()
        )
        async with lock:
            if (cd := _cache.get(filename)) is not None:
                self._central_directory = cd
                return cd
            cd = await super().entries()
            _cache[filename] = cd
            return cd
