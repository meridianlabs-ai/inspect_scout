"""Static bundle generator: materializes a scout project view as a directory.

Produces the ``scout-static-bundle`` v1 layout consumed by the scout viewer's
static-bundle mode (see ts-mono docs/static-bundle-format.md): plain JSON
compressed with zstd — sharded catalogs with per-shard min/max stats, O(1)
per-transcript item files, Arrow IPC scanner dataframes. No parquet, no wasm.
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import shutil
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path as PathlibPath
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote
from uuid import uuid4

import zstandard
from inspect_ai._util.json import to_json_safe
from inspect_ai._util.zip_common import ZipCompressionMethod
from upath import UPath

from .._display._display import display
from ._api_v2_config import DataDirs, build_app_config, resolve_data_dirs
from ._api_v2_scans import encode_scan_row_json, strip_transcripts_data
from ._api_v2_transcripts import project_filter_conditions
from ._api_v2_types import AppConfig, ScanRow
from ._csp import insert_content_security_policy, read_content_security_policy
from .server import _resolve_dist_directory
from .types import ViewConfig

if TYPE_CHECKING:
    import pyarrow as pa

    from .._recorder.recorder import ScanResultsArrow, ScanResultsDF
    from .._transcript.database.database import TranscriptsView
    from .._transcript.types import TranscriptInfo

BUNDLE_FORMAT = "scout-static-bundle"
BUNDLE_VERSION = 1
DEFAULT_SHARD_SIZE = 2000
MAX_COLUMN_VALUES = 1000
SCOUT_CONTEXT_PLACEHOLDER = "</head>"

# Heavy per-row columns served via details/<uuid>.json.zst rather than the
# scanner dataframe (the viewer always excludes them from grid fetches).
DATAFRAME_EXCLUDE_COLUMNS = ["input", "scan_events"]

# Columns in each details/<uuid>.json.zst file (the columns the viewer asks
# the live /scans/{dir}/{scan}/{scanner}/{uuid} endpoint for).
DETAIL_COLUMNS = ["input", "input_type", "input_data", "scan_events"]


class BundleOutputError(Exception):
    """The output directory can't safely hold the bundle."""


async def bundle_view(
    config: ViewConfig,
    output_dir: PathlibPath,
    shard_size: int = DEFAULT_SHARD_SIZE,
    max_details: int | None = None,
    force: bool = False,
) -> None:
    """Materialize a static bundle of the given project view into ``output_dir``.

    The output directory will contain the frontend SPA (copied from the
    resolved dist directory) plus an ``api/`` subdirectory with the
    scout-static-bundle v1 layout: ``manifest.json``, sharded ``.json.zst``
    catalogs, per-transcript item files, and per-scan status/dataframe/detail
    files. The bundle is built next to ``output_dir`` and moved into place
    only once it is complete, so a failure leaves any previous bundle intact.

    Args:
        config: View configuration (project + optional CLI dir overrides).
        output_dir: Local directory to write the bundle to.
        shard_size: Rows per catalog shard.
        max_details: Cap on number of per-row detail blobs baked per scanner.
        force: Replace ``output_dir`` if it is empty or a previous bundle.

    Raises:
        BundleOutputError: ``output_dir`` exists and can't be replaced.
    """
    output_dir = PathlibPath(output_dir).resolve()
    dirs = resolve_data_dirs(config)
    sources = [PathlibPath.cwd(), dirs.transcripts, dirs.scans]
    dist_dir = _resolve_dist_directory()
    bundle_names = {entry.name for entry in dist_dir.iterdir()} | {"api"}
    _check_output_dir(output_dir, force, sources, bundle_names)

    display().print(f"Bundling scout view to {output_dir}")
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    claimed = _claim_output_dir(output_dir)
    staging = output_dir.with_name(f".{output_dir.name}.partial-{uuid4().hex[:8]}")
    try:
        staging.mkdir()
    except OSError as ex:
        if claimed:
            output_dir.rmdir()
        raise BundleOutputError(
            f"Can't build next to {output_dir}: {ex} (the bundle is built in "
            "the same directory and moved into place)"
        ) from ex
    try:
        manifest = await _write_bundle(
            config,
            dirs,
            dist_dir,
            staging,
            shard_size=shard_size,
            max_details=max_details,
        )
        # Check again in case the destination changed during the build.
        if claimed and any(output_dir.iterdir()):
            raise BundleOutputError(
                f"Refusing to replace {output_dir}: it is not empty (another "
                "process wrote to it during the build)"
            )
        if not claimed:
            _check_output_dir(output_dir, force, sources, bundle_names)
        try:
            _swap_in(staging, output_dir, expect_empty=claimed)
        except OSError as ex:
            raise BundleOutputError(
                f"Can't move the bundle into {output_dir}: {ex}"
            ) from ex
    except BaseException:
        if claimed and output_dir.is_dir() and not any(output_dir.iterdir()):
            output_dir.rmdir()
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging)

    transcripts = manifest.get("transcripts", {}).get("row_count", 0)
    display().print(
        f"Bundle complete: {transcripts} transcripts, "
        f"{manifest['scans']['row_count']} scans"
    )


async def _write_bundle(
    config: ViewConfig,
    dirs: DataDirs,
    dist_dir: PathlibPath,
    output_dir: PathlibPath,
    shard_size: int,
    max_details: int | None,
) -> dict[str, Any]:
    """Write every bundle file into ``output_dir``; return the manifest."""
    api_dir = output_dir / "api"
    api_dir.mkdir()

    _copy_dist(dist_dir, output_dir)
    _inject_bundle_context(
        output_dir / "index.html", read_content_security_policy(dist_dir)
    )

    paths = _PathRewriter(
        [
            (dirs.scans, "/scans"),
            (dirs.transcripts, "/transcripts"),
            (PathlibPath.cwd(), "/project"),
            (PathlibPath.home(), "/home"),
        ]
    )
    app_config = _published_app_config(build_app_config(config))
    config_json: dict[str, Any] = _jsonable(app_config)
    for key in ("home_dir", "project_dir"):
        config_json[key] = paths.location(config_json[key])
    for key in ("transcripts", "scans"):
        if config_json.get(key):
            config_json[key]["dir"] = paths.location(config_json[key]["dir"])
    _write_json(api_dir / "config.json", config_json)

    manifest: dict[str, Any] = {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    if dirs.transcripts is not None:
        manifest["transcripts"] = await _bundle_transcripts(
            transcripts_dir=dirs.transcripts,
            transcripts_uri=paths.location(
                app_config.transcripts.dir
                if app_config.transcripts
                else dirs.transcripts
            ),
            api_dir=api_dir,
            paths=paths,
            shard_size=shard_size,
        )
    manifest["scans"] = await _bundle_scans(
        scans_dir=dirs.scans,
        scans_uri=paths.location(app_config.scans.dir),
        api_dir=api_dir,
        paths=paths,
        shard_size=shard_size,
        max_details=max_details,
    )
    # Written last: the viewer's entry point, and how --force recognizes a
    # complete bundle.
    _write_json(api_dir / "manifest.json", manifest)
    return manifest


# The AppConfig fields a bundle's read-only viewer reads. The rest of the
# project config (model, model_args, model_base_url, ...) can hold
# credentials and only feeds surfaces a bundle hides.
_PUBLISHED_APP_CONFIG_FIELDS = {
    "home_dir",
    "project_dir",
    "transcripts",
    "scans",
    "filter",
    "trust_content",
}


def _published_app_config(app_config: AppConfig) -> AppConfig:
    return AppConfig.model_validate(
        app_config.model_dump(include=_PUBLISHED_APP_CONFIG_FIELDS)
    )


def _check_output_dir(
    output_dir: PathlibPath,
    force: bool,
    sources: list[str | PathlibPath | None],
    bundle_names: set[str],
) -> None:
    """Refuse an existing ``output_dir`` unless replacing it is safe.

    ``force`` allows replacing only an empty directory or a previous bundle
    holding nothing but ``bundle_names``, and never one that holds the
    project or the transcripts or scans being bundled.
    """
    if not output_dir.exists():
        return
    if not force:
        raise BundleOutputError(
            f"Output directory already exists: {output_dir} (use --force to overwrite)"
        )
    for source in sources:
        source_path = _local_path(source)
        if source_path is not None and (
            source_path == output_dir or output_dir in source_path.parents
        ):
            raise BundleOutputError(
                f"Refusing to replace {output_dir}: it contains {source_path}"
            )
    if any(output_dir.iterdir()) and not _is_bundle(output_dir):
        raise BundleOutputError(
            f"Refusing to replace {output_dir}: it is not empty and is not "
            "a Scout bundle"
        )
    others = sorted(e.name for e in output_dir.iterdir() if e.name not in bundle_names)
    if others:
        raise BundleOutputError(
            f"Refusing to replace {output_dir}: it holds files a bundle doesn't "
            f"write ({', '.join(others)})"
        )


def _claim_output_dir(output_dir: PathlibPath) -> bool:
    """Create ``output_dir`` if it doesn't exist; return whether this run did.

    Claiming a new destination up front means two runs can't both write to
    it without ``--force``.
    """
    if output_dir.exists():
        return False
    try:
        output_dir.mkdir()
    except FileExistsError as ex:
        raise BundleOutputError(
            f"Output directory already exists: {output_dir} (use --force to overwrite)"
        ) from ex
    return True


def _swap_in(staging: PathlibPath, output_dir: PathlibPath, expect_empty: bool) -> None:
    """Replace ``output_dir`` with ``staging``, keeping it if the move fails.

    With ``expect_empty``, ``output_dir`` is put back untouched if anything
    was written to it.
    """
    previous = output_dir.with_name(f".{output_dir.name}.old-{uuid4().hex[:8]}")
    output_dir.rename(previous)
    if expect_empty and any(previous.iterdir()):
        previous.rename(output_dir)
        raise BundleOutputError(
            f"Refusing to replace {output_dir}: it is not empty (another "
            "process wrote to it during the build)"
        )
    try:
        staging.rename(output_dir)
    except BaseException:
        previous.rename(output_dir)
        raise
    shutil.rmtree(previous)


def _local_path(location: str | PathlibPath | None) -> PathlibPath | None:
    """Resolve a local directory location; None for remote or missing ones."""
    if location is None:
        return None
    path = UPath(location)
    if path.protocol not in ("", "file", "local"):
        return None
    return PathlibPath(path.path).resolve()


def _is_bundle(directory: PathlibPath) -> bool:
    try:
        manifest = json.loads((directory / "api" / "manifest.json").read_bytes())
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and manifest.get("format") == BUNDLE_FORMAT


# A Python traceback frame: File "/path/to/module.py", line N
_TRACEBACK_FILE = re.compile(r'(File )"(/[^"\n]+)"')

# The fields of a serialized inspect_ai ModelConfig.
_MODEL_CONFIG_KEYS = frozenset({"model", "config", "base_url", "model_args", "args"})


def _model_names_only(value: Any) -> Any:
    """Reduce every serialized model config in ``value`` to its model name.

    A model passed to a scanner or a scan job is recorded with its generate
    config, base URL and args, which can hold credentials (API keys, auth
    headers). A bundle is meant to be published.
    """
    if isinstance(value, dict):
        if (
            isinstance(value.get("model"), str)
            and len(value) > 1
            and value.keys() <= _MODEL_CONFIG_KEYS
        ):
            return {"model": value["model"]}
        return {k: _model_names_only(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_model_names_only(v) for v in value]
    return value


def _model_names_in_json(value: str) -> str:
    """``_model_names_only`` for JSON text, which is left as is if unchanged."""
    try:
        parsed = json.loads(value)
    except ValueError:
        return value
    reduced = _model_names_only(parsed)
    return value if reduced == parsed else json.dumps(reduced)


class _PathRewriter:
    """Rewrites the build machine's paths in the fields that hold them.

    A bundle is meant to be published. In location fields (directories,
    ``source_uri``, scan locations, scanner files, the eval ``log``), a path
    under the scans, transcripts or project directory becomes relative to
    ``/scans``, ``/transcripts`` or ``/project``, one elsewhere in the home
    directory relative to ``/home``, and any other absolute local path
    ``/external/<name>``; the longest root wins. In error text the roots are
    replaced where they start a path. Remote locations, relative paths and
    everything else, transcript content included, are published as recorded.
    """

    def __init__(self, roots: list[tuple[str | PathlibPath | None, str]]) -> None:
        mapping: dict[str, str] = {}
        for location, placeholder in roots:
            resolved = _local_path(location)
            # Skip remote locations, and "/", which would match everything.
            if location is None or resolved is None or resolved == resolved.parent:
                continue
            for path in (str(resolved), os.path.abspath(UPath(location).path)):
                mapping.setdefault(path, placeholder)
        self._roots = sorted(
            mapping.items(), key=lambda item: len(item[0]), reverse=True
        )
        self._text_placeholders = {
            spelling: placeholder
            for path, placeholder in self._roots
            for spelling in (path, quote(path))
        }
        spellings = sorted(self._text_placeholders, key=len, reverse=True)
        self._text_pattern = (
            re.compile(
                r"(?<![^\s\"'(\[{=,])(file://)?("
                + "|".join(re.escape(spelling) for spelling in spellings)
                + r")(?=[/\s\"':;,)\]}]|$)"
            )
            if spellings
            else None
        )

    def location(self, value: str) -> str:
        """Rewrite a value that is a location in its entirety."""
        scheme = next((s for s in ("file://", "local://") if value.startswith(s)), "")
        path = unquote(value[len(scheme) :]) if scheme else value
        if not path.startswith("/"):
            return value
        encode = quote if scheme else str
        for root, placeholder in self._roots:
            if path == root or path.startswith(f"{root}/"):
                return f"{scheme}{placeholder}{encode(path[len(root) :])}"
        return f"{scheme}/external/{encode(PathlibPath(path).name)}"

    def text(self, value: str) -> str:
        """Rewrite the roots where they start a path inside free text.

        A traceback frame's file is rewritten as a location, so one outside
        every root becomes ``/external/<name>``.
        """
        value = _TRACEBACK_FILE.sub(
            lambda m: f'{m.group(1)}"{self.location(m.group(2))}"', value
        )
        if self._text_pattern is None:
            return value
        return self._text_pattern.sub(
            lambda m: (m.group(1) or "") + self._text_placeholders[m.group(2)], value
        )

    def transcript(self, info: dict[str, Any]) -> dict[str, Any]:
        """A transcript row (or transcript scanner input) with its locations."""
        info = dict(info)
        if isinstance(info.get("source_uri"), str):
            info["source_uri"] = self.location(info["source_uri"])
        metadata = info.get("metadata")
        if isinstance(metadata, dict) and isinstance(metadata.get("log"), str):
            info["metadata"] = {**metadata, "log": self.location(metadata["log"])}
        return info

    def status(self, status: dict[str, Any], location: str) -> dict[str, Any]:
        """A scan status published at ``location``."""
        status = {**status, "location": location}
        spec = dict(status.get("spec") or {})
        if isinstance(spec.get("scan_file"), str):
            spec["scan_file"] = self.location(spec["scan_file"])
        transcripts = spec.get("transcripts")
        if isinstance(transcripts, dict) and isinstance(
            transcripts.get("location"), str
        ):
            transcripts = {
                **transcripts,
                "location": self.location(transcripts["location"]),
            }
            spec["transcripts"] = transcripts
        if isinstance(transcripts, dict) and isinstance(
            transcripts.get("transcript_ids"), dict
        ):
            spec["transcripts"] = {
                **transcripts,
                "transcript_ids": {
                    tid: self.location(uri) if isinstance(uri, str) else uri
                    for tid, uri in transcripts["transcript_ids"].items()
                },
            }
        if isinstance(spec.get("scanners"), dict):
            spec["scanners"] = {
                name: {**scanner, "file": self.location(scanner["file"])}
                if isinstance(scanner, dict) and isinstance(scanner.get("file"), str)
                else scanner
                for name, scanner in spec["scanners"].items()
            }
        status["spec"] = spec
        status["errors"] = [
            {
                **error,
                **{
                    key: self.text(error[key])
                    for key in ("error", "traceback")
                    if isinstance(error.get(key), str)
                },
            }
            for error in status.get("errors") or []
        ]
        return status

    def transcript_input(self, input_type: Any, value: Any) -> Any:
        """A detail file's scanner input: a transcript's locations only."""
        if input_type != "transcript" or not isinstance(value, str) or not value:
            return value
        parsed = json.loads(value)
        if not isinstance(parsed, dict):
            return value
        return json.dumps(self.transcript(parsed))

    def batch(self, batch: "pa.RecordBatch") -> "pa.RecordBatch":
        """A scanner dataframe batch with its location and error columns."""
        import pyarrow as pa

        rewrite: dict[str, Callable[[str], str]] = {
            "transcript_source_uri": self.location,
            "scanner_file": self.location,
            "transcript_metadata": self._metadata_json,
            "scan_error": self.text,
            "scan_error_traceback": self.text,
            "scanner_params": _model_names_in_json,
        }
        columns = []
        for field, column in zip(batch.schema, batch.columns, strict=True):
            fn = rewrite.get(field.name)
            if fn is not None and (
                pa.types.is_string(field.type) or pa.types.is_large_string(field.type)
            ):
                column = pa.array(
                    [None if v is None else fn(v) for v in column.to_pylist()],
                    type=field.type,
                )
            columns.append(column)
        return pa.RecordBatch.from_arrays(columns, schema=batch.schema)

    def _metadata_json(self, value: str) -> str:
        """Transcript metadata JSON text, its ``log`` rewritten in place."""
        try:
            metadata = json.loads(value)
        except ValueError:
            return value
        log = metadata.get("log") if isinstance(metadata, dict) else None
        if not isinstance(log, str) or self.location(log) == log:
            return value
        for ascii_only in (True, False):
            pair = re.compile(
                r'("log"\s*:\s*)' + re.escape(json.dumps(log, ensure_ascii=ascii_only))
            )
            match = pair.search(value)
            if match:
                replacement = json.dumps(self.location(log), ensure_ascii=ascii_only)
                value = value[: match.end(1)] + replacement + value[match.end() :]
        return value


# ---- output helpers --------------------------------------------------------


def _write_json(path: PathlibPath, value: object) -> None:
    """Write a JSON-serializable value to disk using inspect's safe encoder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_json_bytes(value))


def _write_json_zst(path: PathlibPath, value: object) -> None:
    """Write a zstd-compressed JSON file (`.json.zst`)."""
    _write_bytes_zst(path, _json_bytes(value))


def _write_bytes_zst(path: PathlibPath, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zstandard.ZstdCompressor().compress(data))


def _json_bytes(value: object) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode()
    return to_json_safe(value)


def _jsonable(value: object) -> Any:
    """Round-trip a model/dataclass through inspect's safe JSON encoder."""
    return json.loads(to_json_safe(value))


def _base64url(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).rstrip(b"=").decode()


# ---- catalog sharding ------------------------------------------------------


def _sort_key(value: object) -> tuple[int, float | str]:
    """The bundle's value order (docs/static-bundle-format.md, "Value order").

    Nulls and NaN first, then numbers, then everything else by its text in
    code point order: strings as they are, booleans as ``true``/``false``,
    objects and arrays as ``json.dumps`` text, which is how the server's
    stores hold them.
    """
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return (0, 0.0)
    if isinstance(value, bool):
        return (2, "true" if value else "false")
    if isinstance(value, (int, float)):
        return (1, float(value))
    if isinstance(value, str):
        return (2, value)
    return (2, json.dumps(value))


def _write_catalog(
    rows: list[dict[str, Any]],
    *,
    api_dir: PathlibPath,
    section: str,
    dir_uri: str,
    id_column: str,
    order_column: str,
    order_direction: str,
    shard_size: int,
) -> dict[str, Any]:
    """Shard catalog rows and return the CatalogManifest section.

    Rows are written globally sorted ascending by ``order_column`` (nulls
    first), then by ``id_column``, so the viewer can serve default-order
    pages from a subset of shards using the recorded per-shard min/max, and
    the same input always gives the same shards.
    """
    rows = sorted(
        rows,
        key=lambda r: (_sort_key(r.get(order_column)), _sort_key(r.get(id_column))),
    )

    shards: list[dict[str, Any]] = []
    for i in range(0, len(rows), shard_size):
        chunk = rows[i : i + shard_size]
        rel_path = f"{section}/catalog/shard-{i // shard_size:04d}.json.zst"
        _write_json_zst(api_dir / rel_path, chunk)
        shards.append(
            {
                "path": rel_path,
                "row_count": len(chunk),
                "min": chunk[0].get(order_column),
                "max": chunk[-1].get(order_column),
            }
        )

    column_values = _collect_column_values(rows)
    manifest: dict[str, Any] = {
        "dir": dir_uri,
        "id_column": id_column,
        "row_count": len(rows),
        "default_order": {"column": order_column, "direction": order_direction},
        "shards": shards,
    }
    if column_values:
        rel_path = f"{section}/columns.json"
        _write_json(api_dir / rel_path, column_values)
        manifest["column_values"] = rel_path
    return manifest


def _collect_column_values(
    rows: list[dict[str, Any]],
) -> dict[str, list[Any]]:
    """Precompute sorted distinct scalar values per column.

    Used for filter autocomplete; columns whose cardinality exceeds the
    cap are dropped. ``True``, ``1`` and ``"true"`` stay distinct.
    """
    distincts: dict[str, dict[tuple[tuple[int, float | str], bool], Any]] = {}
    dropped: set[str] = set()
    for row in rows:
        for column, value in row.items():
            if column in dropped:
                continue
            if value is not None and not isinstance(value, (str, int, float, bool)):
                dropped.add(column)
                distincts.pop(column, None)
                continue
            values = distincts.setdefault(column, {})
            values.setdefault((_sort_key(value), isinstance(value, bool)), value)
            if len(values) > MAX_COLUMN_VALUES:
                dropped.add(column)
                del distincts[column]
    return {
        column: [values[key] for key in sorted(values)]
        for column, values in distincts.items()
        if values
    }


# ---- SPA -------------------------------------------------------------------


def _copy_dist(dist_dir: PathlibPath, output_dir: PathlibPath) -> None:
    """Copy dist contents into output_dir (merging at root, not nesting)."""
    for entry in dist_dir.iterdir():
        target = output_dir / entry.name
        if entry.is_dir():
            shutil.copytree(entry, target)
        else:
            shutil.copy2(entry, target)


def _inject_bundle_context(index_path: PathlibPath, policy: str | None) -> None:
    """Inject a <script id='scout_context'> tag into the bundled index.html.

    The SPA's main.tsx detects this tag at boot and switches to static-bundle
    API mode. The viewer's Content-Security-Policy, which ``scout view``
    sends as a header, goes in as a ``<meta>`` so static hosts apply it.
    """
    html = index_path.read_text()
    if policy is not None:
        html = insert_content_security_policy(html, policy)
    context = {"bundle": True, "bundleBaseUrl": "./api"}
    script = (
        '<script id="scout_context" type="application/json">'
        f"{json.dumps(context)}"
        "</script>\n"
    )
    if SCOUT_CONTEXT_PLACEHOLDER not in html:
        raise RuntimeError(
            f"Could not find {SCOUT_CONTEXT_PLACEHOLDER!r} in index.html "
            "(bundled SPA template may have changed)"
        )
    html = html.replace(
        SCOUT_CONTEXT_PLACEHOLDER, script + SCOUT_CONTEXT_PLACEHOLDER, 1
    )
    index_path.write_text(html)


# ---- transcripts -----------------------------------------------------------


async def _bundle_transcripts(
    transcripts_dir: str,
    transcripts_uri: str,
    api_dir: PathlibPath,
    shard_size: int,
    paths: _PathRewriter,
) -> dict[str, Any]:
    """Bake the transcripts catalog + per-transcript item files.

    ``transcripts_uri`` is the directory as ``config.json`` shows it.

    Returns the CatalogManifest section for the bundle manifest.
    """
    from .._query import Query
    from .._transcript.database.factory import transcripts_view

    def catalog(rows: list[dict[str, Any]]) -> dict[str, Any]:
        return _write_catalog(
            rows,
            api_dir=api_dir,
            section="transcripts",
            dir_uri=transcripts_uri,
            id_column="transcript_id",
            order_column="date",
            order_direction="DESC",
            shard_size=shard_size,
        )

    async with transcripts_view(transcripts_dir) as view:
        # The viewer can't apply the project filter (it is SQL), so the
        # bundle holds only the transcripts that pass it.
        query = Query(where=project_filter_conditions())
        infos = [info async for info in view.select(query)]
        # A log and its retry can hold the same sample, so the same id can
        # list twice. The viewer opens an id's one item file either way.
        rows = [paths.transcript(_jsonable(info.model_dump())) for info in infos]
        firsts = {
            info.transcript_id: (info, row)
            for info, row in reversed(list(zip(infos, rows, strict=True)))
        }
        for info, row in firsts.values():
            await _write_transcript_item(view, info, row, api_dir)
    return catalog(rows)


async def _write_transcript_item(
    view: "TranscriptsView",
    info: "TranscriptInfo",
    row: dict[str, Any],
    api_dir: PathlibPath,
) -> None:
    """Write the combined info + messages-events item for one transcript.

    ``row`` is the transcript's catalog row, written as the item's ``info``.
    """
    # Slashes are valid in transcript_id strings — make a filesystem-safe name.
    safe_id = info.transcript_id.replace("/", "_").replace("\\", "_")
    item_path = api_dir / "transcripts" / "items" / f"{safe_id}.json.zst"
    if item_path.exists():
        raise ValueError(
            f"Transcript id {info.transcript_id!r} has the same file name as "
            "another id once '/' and '\\' become '_'"
        )

    result = await view.read_messages_events(info)
    raw_chunks: list[bytes] = []
    async with result.data as data:
        async for chunk in data:
            raw_chunks.append(chunk)
    raw = b"".join(raw_chunks)

    payload = _decompress_payload(raw, result.compression_method)
    merged = _merge_info_into_payload(_json_bytes(row), payload)
    _write_bytes_zst(item_path, merged)


def _merge_info_into_payload(info_json: bytes, payload: bytes) -> bytes:
    """Splice `"info": {...}` into the messages-events JSON object.

    Avoids parsing the (potentially very large) payload just to add a key.
    """
    body = payload.lstrip()
    if not body.startswith(b"{"):
        raise ValueError("messages-events payload is not a JSON object")
    rest = body[1:].lstrip()
    if rest.startswith(b"}"):
        return b'{"info":' + info_json + b"}"
    return b'{"info":' + info_json + b"," + body[1:]


def _decompress_payload(raw: bytes, compression: ZipCompressionMethod | None) -> bytes:
    """Decompress raw transcript bytes to plain UTF-8 JSON."""
    if compression is None or compression == ZipCompressionMethod.STORED:
        return raw
    if compression == ZipCompressionMethod.ZSTD:
        # Use streaming API — server-emitted zstd frames omit the content
        # size in the header, so the one-shot .decompress() can't size the
        # output buffer.
        return zstandard.ZstdDecompressor().stream_reader(raw).read()
    if compression == ZipCompressionMethod.DEFLATE:
        import zlib

        # ZIP DEFLATE is raw (RFC 1951), not zlib-wrapped (RFC 1950).
        return zlib.decompress(raw, -zlib.MAX_WBITS)
    raise ValueError(f"Unsupported compression method: {compression}")


# ---- scans -----------------------------------------------------------------


async def _bundle_scans(
    scans_dir: str,
    scans_uri: str,
    api_dir: PathlibPath,
    shard_size: int,
    max_details: int | None,
    paths: _PathRewriter,
) -> dict[str, Any]:
    """Bake the scans catalog + per-scan status/dataframes/details.

    Item directories are keyed by each scan's path relative to the scans
    directory. ``scans_uri`` is that directory as ``config.json`` shows it.

    Returns the CatalogManifest section for the bundle manifest.
    """
    from .._query import Query
    from .._scanjobs import scan_jobs_view

    # Canonical, because the scan index cache is keyed by this string
    # ('./scans' would share one cache across projects) and so that scan
    # locations sit under it even when it is reached through a symlink.
    scans_base = UPath(scans_dir).resolve()
    async with await scan_jobs_view(str(scans_base)) as view:
        rows = [row async for row in view.select(Query())]

    # Each scan is published at the path the viewer derives its item key
    # from: scans.dir plus the scan's path relative to it.
    published_base = paths.location(str(scans_base)).rstrip("/")
    catalog_rows: list[dict[str, Any]] = []
    for row in rows:
        scan_rel = UPath(row.location).relative_to(scans_base).as_posix()
        # A file: URI location is decoded by the viewer, so encode the path.
        encoded = quote(scan_rel) if published_base.startswith("file://") else scan_rel
        published = f"{published_base}/{encoded}"
        await _write_scan_item(
            location=row.location,
            published_location=published,
            item_dir=api_dir / "scans" / "items" / _base64url(scan_rel),
            max_details=max_details,
            paths=paths,
        )
        catalog_row = {**_scan_catalog_row(row), "location": published}
        if isinstance(catalog_row.get("scan_file"), str):
            catalog_row["scan_file"] = paths.location(catalog_row["scan_file"])
        catalog_rows.append(catalog_row)

    return _write_catalog(
        catalog_rows,
        api_dir=api_dir,
        section="scans",
        dir_uri=scans_uri,
        id_column="scan_id",
        order_column="timestamp",
        order_direction="DESC",
        shard_size=shard_size,
    )


def _scan_catalog_row(row: ScanRow) -> dict[str, Any]:
    """A scans catalog row, with ``timestamp`` as the scan store's text.

    The store keeps ``isoformat()`` text (``+00:00``, where JSON encoding
    writes ``Z``), and filters and sorting compare that text.
    """
    catalog_row: dict[str, Any] = _jsonable(row.model_dump())
    catalog_row["scan_args"] = _model_names_only(catalog_row.get("scan_args"))
    if row.timestamp is not None:
        catalog_row["timestamp"] = row.timestamp.isoformat()
    return catalog_row


async def _write_scan_item(
    location: str,
    published_location: str,
    item_dir: PathlibPath,
    max_details: int | None,
    paths: _PathRewriter,
) -> None:
    from .._scanresults import scan_results_arrow_async, scan_results_df_async

    item_dir.mkdir(parents=True, exist_ok=True)

    status = strip_transcripts_data(
        await scan_results_df_async(location, rows="transcripts")
    )
    status_json: dict[str, Any] = _jsonable(_without_model_settings(status))
    # describes a scan call, not the stored scan; the live API leaves it out too
    status_json.pop("interrupted", None)
    _write_json(item_dir / "status.json", paths.status(status_json, published_location))

    arrow = await scan_results_arrow_async(location)
    for scanner in arrow.scanners:
        _write_scanner(arrow, scanner, item_dir, max_details, paths)


def _without_model_settings(status: "ScanResultsDF") -> "ScanResultsDF":
    """Strip model settings from the scan spec before publishing it.

    Keeps only model names in the spec, its scanners and job args, and drops
    the spec's generate config.

    Model args, base URLs and generate config can hold credentials (API keys,
    auth headers), and a bundle is meant to be published.
    """
    from inspect_ai.model._model_config import ModelConfig

    def name_only(config: ModelConfig) -> ModelConfig:
        return ModelConfig(model=config.model)

    spec = status.spec
    if spec.model is not None:
        spec.model = name_only(spec.model)
    if spec.model_roles is not None:
        spec.model_roles = {
            role: [name_only(c) for c in config]
            if isinstance(config, list)
            else name_only(config)
            for role, config in spec.model_roles.items()
        }
    for scanner in spec.scanners.values():
        scanner.params = _model_names_only(scanner.params)
    spec.scan_args = _model_names_only(spec.scan_args)
    # The scan-level generate config (extra headers and the like); the
    # viewer doesn't show it.
    spec.generate_config = None
    return status


def _write_scanner(
    arrow: "ScanResultsArrow",
    scanner: str,
    item_dir: PathlibPath,
    max_details: int | None,
    paths: _PathRewriter,
) -> None:
    """Write a scanner's dataframe and its per-row detail files.

    The dataframe mirrors the live /scans/{dir}/{scan}/{scanner} endpoint
    (Arrow IPC, LZ4) without the heavy columns the viewer never fetches in
    grids. Those are served from ``details/<scanner>/<uuid>.json.zst``, as
    the live /scans/{dir}/{scan}/{scanner}/{uuid} endpoint would return them.
    """
    import pyarrow.ipc as pa_ipc

    frame_path = item_dir / "scanners" / f"{scanner}.arrow"
    details_dir = item_dir / "details" / scanner
    frame_path.parent.mkdir(parents=True, exist_ok=True)

    with arrow.reader(scanner, exclude_columns=[]) as reader:
        all_columns = reader.schema.names

    with (
        arrow.reader(scanner, exclude_columns=DATAFRAME_EXCLUDE_COLUMNS) as reader,
        frame_path.open("wb") as sink,
        pa_ipc.new_stream(
            sink,
            reader.schema,
            options=pa_ipc.IpcWriteOptions(compression="lz4"),
        ) as writer,
    ):
        for batch in reader:
            writer.write_batch(paths.batch(batch))

    # Scans written before result rows had a uuid get no detail files, as
    # the live endpoint can't look their rows up either.
    if "uuid" not in all_columns or max_details == 0:
        return
    detail_columns = [c for c in [*DETAIL_COLUMNS, "input_storage"] if c in all_columns]
    remaining = max_details
    with arrow.reader(
        scanner,
        exclude_columns=[c for c in all_columns if c not in ["uuid", *detail_columns]],
    ) as reader:
        for batch in reader:
            part = batch if remaining is None else batch.slice(0, remaining)
            values = {c: part.column(c).to_pylist() for c in detail_columns}
            for i, uuid in enumerate(part.column("uuid").to_pylist()):
                if uuid is None:
                    continue
                detail = {
                    c: values[c][i] if c in values else None for c in DETAIL_COLUMNS
                }
                if (
                    "input_storage" in values
                    and values["input_storage"][i] == "reference"
                ):
                    detail.update(
                        input=None,
                        input_data=None,
                        input_storage="reference",
                        input_error={
                            "reason": "not_resolved",
                            "message": "This bundle does not include the referenced input.",
                        },
                    )
                else:
                    detail["input"] = paths.transcript_input(
                        detail["input_type"], detail["input"]
                    )
                _write_bytes_zst(
                    details_dir / _detail_file_name(uuid),
                    encode_scan_row_json(detail).encode(),
                )
            if remaining is not None:
                remaining -= part.num_rows
                if remaining <= 0:
                    return


def _detail_file_name(uuid: str) -> str:
    """The detail file for a result row; rejects ids that aren't a file name."""
    name = f"{uuid}.json.zst"
    if PathlibPath(name).name != name or uuid in ("", ".", ".."):
        raise ValueError(f"Scan result uuid is not a valid file name: {uuid!r}")
    return name
