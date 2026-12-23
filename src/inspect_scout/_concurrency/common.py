from dataclasses import dataclass, fields
from functools import reduce
from typing import (
    AbstractSet,
    Any,
    AsyncContextManager,
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Literal,
    NamedTuple,
    Protocol,
)

from .._scanner.result import ResultReport
from .._scanner.scanner import Scanner
from .._transcript.handle import TranscriptHandle
from .._transcript.transcripts import TranscriptsReader
from .._transcript.types import MetadataFilter, Transcript, TranscriptInfo


@dataclass
class ScanMetrics:
    """Encapsulates all worker-related metrics."""

    process_count: int = 0
    task_count: int = 0
    tasks_idle: int = 0
    tasks_parsing: int = 0
    tasks_scanning: int = 0
    buffered_scanner_jobs: int = 0
    completed_scans: int = 0
    # RSS for now, but we can revisit
    memory_usage: int = 0
    batch_pending: int = 0
    batch_failures: int = 0
    batch_oldest_created: int | None = None


def _min_or_value(a: int | None, b: int | None) -> int | None:
    return b if a is None else a if b is None else min(a, b)


_MIN_FIELDS = {"batch_oldest_created"}


def sum_metrics(metrics_list: Iterable[ScanMetrics]) -> ScanMetrics:
    def combine_metrics(a: ScanMetrics, b: ScanMetrics) -> ScanMetrics:
        combined: dict[str, Any] = {
            f.name: (
                _min_or_value(getattr(a, f.name), getattr(b, f.name))
                if f.name in _MIN_FIELDS
                else getattr(a, f.name) + getattr(b, f.name)
            )
            for f in fields(ScanMetrics)
        }
        return ScanMetrics(**combined)

    return reduce(combine_metrics, metrics_list, ScanMetrics())


class ParseJob(NamedTuple):
    """Represents a unit of work for parsing/filtering a transcript in preparation for scanning with multiple scanners."""

    transcript_info: TranscriptInfo
    """Metadata identifying which transcript to process."""

    scanner_indices: AbstractSet[int]
    """Indices into the scanner list indicating which scanners need to process this transcript."""


class ScannerJob(NamedTuple):
    """Represents a unit of work for filtering a union transcript and scanning it with a specific scanner."""

    union_transcript: Transcript | TranscriptHandle
    """Transcript pre-filtered with the union of ALL scanners' content filters.

    On the streaming path this is one `TranscriptHandle` shared by the lead
    and all of its followers.

    This contains a superset of the data needed by all scanners and typically needs
    to be filtered again per-scanner (based on that scanner's specific content filter)
    before being passed to the scanner.
    """

    scanner: Scanner[Any]
    """The specific scanner to apply to the (further filtered) transcript."""

    scanner_name: str
    """The name of the scanner within the scan job."""

    followers: tuple["ScannerJob", ...] = ()
    """Followers held back until this job (the "lead") completes.

    The first scanner for a transcript runs alone so its generate call can
    populate the prompt cache; once it completes, followers are enqueued to
    hit the warm cache.
    """

    on_complete: Callable[[], Awaitable[None]] | None = None
    """Awaited once by the strategy: by the job's finish step after its last
    item scan ends, or by the teardown drain if the job does not finish.

    Closes the shared `TranscriptHandle` once the last job (lead + all
    followers) has finished. `None` for the materialized-`Transcript` path.

    It must be cheap and total: the drain runs it after the reader context
    manager has exited and swallows whatever it raises (`single_process.py`).
    """

    union_metadata: MetadataFilter = None
    """`metadata` filter `union_transcript` was read with: `False` only when
    every scanner in the scan declined metadata."""

    @property
    def transcript_info(self) -> TranscriptInfo:
        """Info for the union transcript, without its content.

        A worker process sends it to the parent with each job's results.
        """
        union = self.union_transcript
        if isinstance(union, Transcript):
            return TranscriptInfo.model_construct(
                **{name: getattr(union, name) for name in TranscriptInfo.model_fields}
            )
        return union.info


class LoaderItemJob(NamedTuple):
    """One loader item of a `ScannerJob`: the unit of work of the strategy."""

    scanner_job: ScannerJob
    """The job whose loader yielded this item."""

    scan: Callable[[], Awaitable[ResultReport | None]]
    """Scan one pulled item. None: the item has no input ids, record nothing."""


ScanFunction = Callable[[ScannerJob], AsyncGenerator[LoaderItemJob, None]]
"""Pull the items of a `ScannerJob`'s loader, one `LoaderItemJob` per item."""


ParseFunctionResult = (
    tuple[Literal[True], ScannerJob] | tuple[Literal[False], list[ResultReport]]
)
"""Result of parsing a transcript for scanning.

Success branch carries the lead `ScannerJob` (with any followers attached
on its `followers` field). Failure branch carries one `ResultReport` per
affected scanner — parse failure is recorded as an error per scanner.
"""


ReaderCMFactory = Callable[[], AsyncContextManager[TranscriptsReader]]
"""Factory that yields a context-managed `TranscriptsReader`.

The strategy opens the CM once at startup and passes the resulting reader
to each ``parse_function`` call. In single-process mode the factory yields
an already-open reader (no-close wrapper); in multi-process mode each
worker creates its own.
"""


class ConcurrencyStrategy(Protocol):
    """Callable strategy interface (Strategy Pattern) for executing scanner work.

    This callable protocol allows either a plain async function or a class with
    an ``__call__`` coroutine method to serve as a concurrency strategy.

    Implementations control HOW work items are scheduled and executed while the
    caller supplies WHAT to execute through the `item_processor` callback.
    """

    async def __call__(
        self,
        *,
        parse_jobs: AsyncIterator[ParseJob],
        parse_function: Callable[
            [ParseJob, TranscriptsReader], Awaitable[ParseFunctionResult]
        ],
        scan_function: ScanFunction,
        record_results: Callable[
            [TranscriptInfo, str, list[ResultReport]], Awaitable[None]
        ],
        update_metrics: Callable[[ScanMetrics], None],
        reader_cm_factory: ReaderCMFactory,
    ) -> None: ...
