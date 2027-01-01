"""Scans REST API endpoints."""

import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from typing import Any, Iterable, Sequence

import anyio
import pyarrow.ipc as pa_ipc
from fastapi import APIRouter, HTTPException, Path, Request, Response
from fastapi import Query as QueryParam
from fastapi.responses import StreamingResponse
from inspect_ai._util.file import file
from inspect_ai.model import ModelConfig
from send2trash import send2trash
from starlette.status import (
    HTTP_400_BAD_REQUEST,
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_500_INTERNAL_SERVER_ERROR,
)
from upath import UPath

from .._query import Query, ScalarValue
from .._query.order_by import OrderBy
from .._recorder.active_scans_store import ActiveScanInfo, active_scans_store
from .._recorder.factory import scan_recorder_for_location
from .._recorder.recorder import ScanResultsDF
from .._scanjob_config import ScanJobConfig
from .._scanjobs import scan_jobs_view
from .._scanresults import scan_results_arrow_async, scan_results_df_async
from .._transcript.eval_log import JSON_COLUMNS
from ._api_v2_types import (
    ActiveScansResponse,
    DistinctRequest,
    ScanRow,
    ScansRequest,
    ScansResponse,
    ScanStatus,
)
from ._input_reference import InputReferenceResolver, InputReferenceUnavailable
from ._pagination_helpers import build_pagination_context
from ._server_common import InspectPydanticJSONResponse, decode_base64url
from .invalidationTopics import notify_topics

# Scan result columns that are stored as pre-serialized JSON strings in
# parquet, in addition to the transcript-level JSON_COLUMNS.
_SCAN_JSON_COLUMNS = frozenset(JSON_COLUMNS) | {"scan_events", "input_data"}

_REFERENCE_COLUMNS = [
    "input_storage",
    "transcript_id",
    "transcript_source_uri",
    "transcript_task_id",
    "transcript_task_repeat",
    "input_content",
]


def encode_scan_row_json(row: dict[str, Any]) -> str:
    """Encode scan result columns as a JSON object.

    Columns in ``_SCAN_JSON_COLUMNS`` are pre-serialized JSON strings in
    parquet and are embedded raw to avoid double-encoding; other columns
    are serialized with ``json.dumps()``.
    """
    parts: list[str] = []
    for col, value in row.items():
        if value is None:
            serialized = "null"
        elif col in _SCAN_JSON_COLUMNS and isinstance(value, str) and value:
            serialized = value
        else:
            serialized = json.dumps(value)
        parts.append(json.dumps(col) + ":" + serialized)
    return "{" + ",".join(parts) + "}"


def strip_transcripts_data(status: ScanResultsDF) -> ScanResultsDF:
    """Drop the inline transcripts data from a scan status before serving it."""
    if status.spec.transcripts:
        status.spec.transcripts = status.spec.transcripts.model_copy(
            update={"data": None}
        )
    return status


# TODO: temporary simulation tracking currently running scans (by location path)
_running_scans: set[str] = set()


def _build_scan_zip(scan_path: UPath) -> Response:
    """Build a zip archive of all files in a scan directory."""
    if not scan_path.exists():
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND,
            detail=f"Scan not found: {scan_path}",
        )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for child in scan_path.iterdir():
            if child.is_file():
                with file(child.as_posix(), "rb") as f:
                    zf.writestr(child.name, f.read())

    scan_id = scan_path.name
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{scan_id}.zip"',
        },
    )


def create_scans_router(
    streaming_batch_size: int = 1024,
    input_reference_resolver: InputReferenceResolver | None = None,
) -> APIRouter:
    """Create scans API router.

    Args:
        streaming_batch_size: Batch size for Arrow IPC streaming.
        input_reference_resolver: Optional host resolver for reference inputs.

    Returns:
        Configured APIRouter with scans endpoints.
    """
    router = APIRouter(tags=["scans"])

    @router.post(
        "/scans/{dir}",
        response_class=InspectPydanticJSONResponse,
        summary="List scans",
        description="Returns scans from specified directory. "
        "Optional filter condition uses SQL-like DSL. Optional order_by for sorting results. "
        "Optional pagination for cursor-based pagination.",
    )
    async def scans(
        dir: str = Path(description="Scans directory (base64url-encoded)"),
        body: ScansRequest | None = None,
    ) -> ScansResponse:
        """Filter scan jobs from the scans directory."""
        scans_dir = decode_base64url(dir)

        ctx = build_pagination_context(body, "scan_id")

        async with await scan_jobs_view(scans_dir) as view:
            count = await view.count(Query(where=ctx.filter_conditions or []))
            results = [
                scan_row
                async for scan_row in view.select(
                    Query(
                        where=ctx.conditions or [],
                        limit=ctx.limit,
                        order_by=ctx.db_order_columns or [],
                    )
                )
            ]

        if ctx.needs_reverse:
            results = list(reversed(results))

        next_cursor = None
        if (
            body
            and body.pagination
            and len(results) == body.pagination.limit
            and results
        ):
            edge = results[-1] if body.pagination.direction == "forward" else results[0]
            next_cursor = _build_scans_cursor(edge, ctx.order_columns)

        return ScansResponse(items=results, total_count=count, next_cursor=next_cursor)

    @router.post(
        "/scans/{dir}/distinct",
        summary="Get distinct column values",
        description="Returns distinct values for a column, optionally filtered.",
    )
    async def scans_distinct(
        dir: str = Path(description="Scans directory (base64url-encoded)"),
        body: DistinctRequest | None = None,
    ) -> list[ScalarValue]:
        """Get distinct values for a column."""
        scans_dir = decode_base64url(dir)
        if body is None:
            return []
        async with await scan_jobs_view(scans_dir) as view:
            return await view.distinct(body.column, body.filter)

    @router.get(
        "/scans/active",
        response_model=ActiveScansResponse,
        response_class=InspectPydanticJSONResponse,
        summary="Get active scans",
        description="Returns info on all currently running scans.",
    )
    async def active_scans() -> ActiveScansResponse:
        """Get info on all active scans from the KV store."""
        with active_scans_store() as store:
            return ActiveScansResponse(items=store.read_all())

    @router.post(
        "/startscan",
        response_model=ScanStatus,
        response_class=InspectPydanticJSONResponse,
        summary="Run llm_scanner",
        description="Runs a scan using llm_scanner with the provided ScanJobConfig.",
    )
    async def run_llm_scanner(body: ScanJobConfig) -> ScanStatus:
        """Run an llm_scanner scan via subprocess."""
        _reject_model_role_credentials(body)
        proc, temp_path, _stdout_lines, stderr_lines = _spawn_scan_subprocess(body)
        pid = proc.pid

        active_info = await _wait_for_active_scan(pid)

        if os.path.exists(temp_path):
            os.unlink(temp_path)

        if active_info is None:
            exit_code = proc.poll()
            if exit_code is not None:
                proc.wait(timeout=1)
                stderr = b"".join(stderr_lines)
                error_msg = stderr.decode() if stderr else "Unknown error"
                raise HTTPException(
                    status_code=HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"Scan subprocess exited with code {exit_code}: {error_msg}",
                )
            else:
                proc.terminate()
                raise HTTPException(
                    status_code=HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Scan subprocess failed to register within timeout",
                )

        return await scan_recorder_for_location(active_info.location).status(
            active_info.location
        )

    @router.get(
        "/scans/{dir}/{scan}",
        response_model=ScanStatus,
        response_class=InspectPydanticJSONResponse,
        summary="Get scan status",
        description="Returns detailed status and metadata for a single scan. "
        "Send Accept: application/zip to download the scan directory as a zip archive.",
        responses={
            200: {
                "content": {
                    "application/zip": {
                        "description": "Zip archive of the scan directory "
                        "when Accept: application/zip is sent.",
                    },
                },
            }
        },
    )
    async def scan(
        request: Request,
        dir: str = Path(description="Scans directory (base64url-encoded)"),
        scan: str = Path(description="Scan path (base64url-encoded)"),
    ) -> ScanStatus | Response:
        """Get detailed status for a single scan.

        Content negotiation: returns JSON by default, or a zip archive
        when the client sends Accept: application/zip.
        """
        scans_dir = decode_base64url(dir)
        scan_path = UPath(scans_dir) / decode_base64url(scan)

        accept = request.headers.get("accept", "")
        if "application/zip" in accept:
            return await anyio.to_thread.run_sync(lambda: _build_scan_zip(scan_path))

        try:
            recorder_status_with_df = await scan_results_df_async(
                str(scan_path), rows="transcripts"
            )

            return strip_transcripts_data(recorder_status_with_df)
        except FileNotFoundError as err:
            raise HTTPException(
                status_code=HTTP_404_NOT_FOUND,
                detail=f"Scan not found: {scan_path}",
            ) from err

    @router.get(
        "/scans/{dir}/{scan}/{scanner}",
        summary="Get scanner dataframe containing results for all transcripts",
        description="Streams scanner results as Arrow IPC format with LZ4 compression. "
        "Use exclude_column to omit heavy columns from the response.",
    )
    async def scan_df(
        dir: str = Path(description="Scans directory (base64url-encoded)"),
        scan: str = Path(description="Scan path (base64url-encoded)"),
        scanner: str = Path(description="Scanner name"),
        exclude_column: list[str] = QueryParam(  # noqa: B008
            default=[],
            description="Column names to exclude (repeat for multiple)",
        ),
    ) -> Response:
        """Stream scanner results as Arrow IPC with LZ4 compression."""
        excluded = [c.strip() for c in exclude_column if c.strip()]

        scans_dir = decode_base64url(dir)
        scan_path = UPath(scans_dir) / decode_base64url(scan)

        result = await scan_results_arrow_async(str(scan_path))
        if scanner not in result.scanners:
            raise HTTPException(
                status_code=HTTP_404_NOT_FOUND,
                detail=f"Scanner '{scanner}' not found in scan results",
            )

        def stream_as_arrow_ipc() -> Iterable[bytes]:
            buf = io.BytesIO()

            with result.reader(
                scanner,
                streaming_batch_size=streaming_batch_size,
                exclude_columns=excluded,
            ) as reader:
                with pa_ipc.new_stream(
                    buf,
                    reader.schema,
                    options=pa_ipc.IpcWriteOptions(compression="lz4"),
                ) as writer:
                    for batch in reader:
                        writer.write_batch(batch)

                        data = buf.getvalue()
                        if data:
                            yield data
                            buf.seek(0)
                            buf.truncate(0)

                remaining = buf.getvalue()
                if remaining:
                    yield remaining

        return StreamingResponse(
            content=stream_as_arrow_ipc(),
            media_type="application/vnd.apache.arrow.stream; codecs=lz4",
        )

    @router.get(
        "/scans/{dir}/{scan}/{scanner}/{uuid}",
        summary="Get specific columns for a result row",
        description="Returns requested columns as a JSON object. "
        "Repeat the `column` query parameter for each column.",
    )
    async def scanner_row(
        request: Request,
        dir: str = Path(description="Scans directory (base64url-encoded)"),
        scan: str = Path(description="Scan path (base64url-encoded)"),
        scanner: str = Path(description="Scanner name"),
        uuid: str = Path(description="UUID of the specific result row"),
        column: list[str] = QueryParam(  # noqa: B008
            default=[],
            description="Column names to return (repeat for multiple)",
        ),
    ) -> Response:
        """Retrieve specific columns for a result row as a JSON object.

        Columns in ``JSON_COLUMNS`` are pre-serialized JSON strings in
        parquet — embedded raw in the response without re-encoding.
        All other columns are serialized with ``json.dumps()``.

        A reference row's failure to resolve is reported in ``input_error``
        rather than as an error status, so the other columns still arrive.
        """
        if not column:
            raise HTTPException(
                status_code=HTTP_400_BAD_REQUEST,
                detail="Missing required query parameter: column",
            )

        requested = list(dict.fromkeys(c.strip() for c in column if c.strip()))

        scans_dir = decode_base64url(dir)
        scan_path = UPath(scans_dir) / decode_base64url(scan)

        result = await scan_results_arrow_async(str(scan_path))
        if scanner not in result.scanners:
            raise HTTPException(
                status_code=HTTP_404_NOT_FOUND,
                detail=f"Scanner '{scanner}' not found in scan results",
            )

        resolve_input = "input" in requested or "input_data" in requested
        fetch = (
            list(dict.fromkeys(requested + _REFERENCE_COLUMNS))
            if resolve_input
            else requested
        )
        try:
            row = await anyio.to_thread.run_sync(
                result.get_fields, scanner, "uuid", uuid, fetch
            )
        except (KeyError, ValueError) as err:
            raise HTTPException(
                status_code=HTTP_404_NOT_FOUND,
                detail=f"No row found for uuid: {uuid}",
            ) from err

        values = {col: row[col] for col in requested}
        if resolve_input and row.get("input_storage") == "reference":
            # A refusal must never expose stale inline values in a reference row.
            resolved = None
            if input_reference_resolver is None:
                values["input_error"] = {
                    "reason": "not_resolved",
                    "message": "This result's input is stored by reference, "
                    "and this server does not resolve references.",
                }
            else:
                reference = {key: row[key] for key in _REFERENCE_COLUMNS}
                try:
                    resolved = await input_reference_resolver(
                        request, reference, result.spec.transcripts
                    )
                except InputReferenceUnavailable as ex:
                    values["input_error"] = {"reason": ex.reason, "message": ex.message}
            if "input" in values:
                values["input"] = resolved.input if resolved else None
            if "input_data" in values:
                values["input_data"] = resolved.input_data if resolved else None

        return Response(
            content=encode_scan_row_json(values),
            media_type="application/json",
        )

    @router.delete(
        "/scans/{dir}/{scan}",
        status_code=204,
        summary="Delete a scan",
        description="Deletes a scan directory. Returns 409 Conflict if scan is active.",
    )
    async def delete_scan(
        dir: str = Path(description="Scans directory (base64url-encoded)"),
        scan: str = Path(description="Scan path (base64url-encoded)"),
    ) -> None:
        """Delete a scan directory."""
        scans_dir = decode_base64url(dir)
        scan_path = UPath(scans_dir) / decode_base64url(scan)

        # Check if scan exists
        if not scan_path.exists():
            raise HTTPException(
                status_code=HTTP_404_NOT_FOUND,
                detail="Scan not found",
            )

        # Check if scan is active (prevent deletion of running scans)
        scan_location_str = str(scan_path)
        with active_scans_store() as store:
            active_scans = store.read_all()
            for active_info in active_scans.values():
                if active_info.location == scan_location_str:
                    raise HTTPException(
                        status_code=HTTP_409_CONFLICT,
                        detail=f"Cannot delete active scan: {active_info.scan_id}",
                    )

        send2trash(scan_path.path)

        # Notify clients to invalidate scan caches
        await notify_topics(["scans"])

    return router


def _build_scans_cursor(
    row: ScanRow,
    order_columns: Sequence[OrderBy],
) -> dict[str, Any]:
    """Build cursor from ScanRow using sort columns."""
    cursor: dict[str, Any] = {}
    for ob in order_columns:
        column = ob.column
        value = getattr(row, column, None)
        # Handle timestamp serialization
        if column == "timestamp" and value is not None:
            cursor[column] = value.isoformat()
        else:
            cursor[column] = value
    return cursor


def _tee_pipe(
    pipe: io.BufferedReader, dest: io.TextIOWrapper, accumulator: list[bytes]
) -> None:
    """Read from pipe, write to dest, and accumulate."""
    for line in pipe:
        dest.buffer.write(line)
        dest.buffer.flush()
        accumulator.append(line)
    pipe.close()


def _reject_model_role_credentials(config: ScanJobConfig) -> None:
    # the job file written for the subprocess holds the serialized config,
    # which drops or redacts credentials
    for role, model in (config.model_roles or {}).items():
        if not isinstance(model, ModelConfig):
            continue
        written = model.model_dump()
        changed = [
            f"args.{arg}"
            for arg, value in model.args.items()
            if arg not in written["args"] or written["args"][arg] != value
        ]
        changed += [
            f"config.{field}"
            for field, value in model.config.model_dump().items()
            if written["config"][field] != value
        ]
        if written["base_url"] != model.base_url:
            changed.append("base_url")
        if changed:
            raise HTTPException(
                status_code=HTTP_400_BAD_REQUEST,
                detail=f"Model role '{role}' has settings ({', '.join(changed)}) that "
                + "are dropped or redacted when the job is passed to the scan. "
                + "Provide them through the environment of the server.",
            )


def _spawn_scan_subprocess(
    config: ScanJobConfig,
) -> tuple[subprocess.Popen[bytes], str, list[bytes], list[bytes]]:
    """Spawn a subprocess to run the scan."""
    f = tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", prefix="scout_scan_config_", delete=False
    )
    try:
        with f:
            f.write(config.model_dump_json(exclude_none=True))

        proc = subprocess.Popen(
            ["scout", "scan", f.name],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

        stdout_lines: list[bytes] = []
        stderr_lines: list[bytes] = []

        assert proc.stdout is not None
        assert proc.stderr is not None

        threading.Thread(
            target=_tee_pipe, args=(proc.stdout, sys.stdout, stdout_lines), daemon=True
        ).start()
        threading.Thread(
            target=_tee_pipe, args=(proc.stderr, sys.stderr, stderr_lines), daemon=True
        ).start()

        return proc, f.name, stdout_lines, stderr_lines
    except Exception:
        os.unlink(f.name)
        raise


async def _wait_for_active_scan(
    pid: int,
    timeout_seconds: float = 10.0,
    poll_interval: float = 0.5,
) -> ActiveScanInfo | None:
    """Wait for an active scan to appear for the given PID."""
    start = time.time()

    while time.time() - start < timeout_seconds:
        with active_scans_store() as store:
            info = store.read_by_pid(pid)
            if info is not None:
                return info
        await asyncio.sleep(poll_interval)

    return None
