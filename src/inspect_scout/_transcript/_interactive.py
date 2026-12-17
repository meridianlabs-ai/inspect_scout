"""Scheduling for a single transcript read on the viewer's event loop."""

from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from fnmatch import fnmatchcase
from typing import TypeVar

import anyio
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.file import FileInfo, filesystem
from typing_extensions import TypeVarTuple, Unpack, override

_T = TypeVar("_T")
_Args = TypeVarTuple("_Args")
_interactive = ContextVar("interactive_read", default=False)


@asynccontextmanager
async def interactive_read() -> AsyncIterator[None]:
    """Use workers for blocking work and read remote ZIP members in place.

    The request owns its view and awaits each operation in sequence. Scans
    can share a connection across tasks and keep their synchronous scheduling.
    """
    token = _interactive.set(True)
    try:
        # Inspect also opens the ambient filesystem to read renamed log headers.
        async with ReadFilesystem():
            yield
    finally:
        _interactive.reset(token)


def is_interactive() -> bool:
    return _interactive.get()


async def run_sync(func: Callable[[Unpack[_Args]], _T], *args: Unpack[_Args]) -> _T:
    """Offload a blocking step when serving an interactive read."""
    if is_interactive():
        return await anyio.to_thread.run_sync(func, *args)
    return func(*args)


async def select_rows(rows: Iterator[_T]) -> Iterable[_T]:
    """Run a point query on a worker, preserving lazy iteration for scans."""
    if is_interactive():
        return await anyio.to_thread.run_sync(list, rows)
    return rows


def _local_read(path: str) -> bool:
    return is_interactive() and (
        "://" not in path or path.startswith(("file://", "local://"))
    )


class ReadFilesystem(AsyncFilesystem):
    """Keep local stat calls, including ZIP suffix lookups, off the viewer loop."""

    @override
    async def info(self, filename: str) -> FileInfo:
        if _local_read(filename):
            return await run_sync(filesystem(filename).info, filename)
        return await super().info(filename)


async def matching_files(
    base: str, pattern: str, *, recursive: bool = False
) -> list[str]:
    """List database files without blocking on a local directory walk."""
    if _local_read(base):
        # AsyncFilesystem.iter_files calls synchronous fsspec methods locally.
        def list_local() -> list[str]:
            fs = filesystem(base).fs
            names = (
                fs.find(base)
                if recursive
                else (
                    entry["name"]
                    for entry in fs.ls(base, detail=True)
                    if entry["type"] == "file"
                )
            )
            return [
                name for name in names if fnmatchcase(name.rsplit("/", 1)[-1], pattern)
            ]

        return await run_sync(list_local)
    async with AsyncFilesystem() as fs:
        return [
            name async for name in fs.iter_files(base, pattern, recursive=recursive)
        ]
