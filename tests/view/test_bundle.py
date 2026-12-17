"""Tests for the static bundle generator (scout view bundle)."""

import base64
import html
import json
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import pyarrow as pa
import pyarrow.ipc as pa_ipc
import pyarrow.parquet as pq
import pytest
import zstandard
from inspect_ai._util.path import chdir
from inspect_ai.model import GenerateConfig
from inspect_scout import Result, Scanner, scan, scanner
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._transcript.types import Transcript
from inspect_scout._view._bundle import (
    BUNDLE_FORMAT,
    BUNDLE_VERSION,
    BundleOutputError,
    _collect_column_values,
    _merge_info_into_payload,
    _sort_key,
    _write_catalog,
    bundle_view,
)
from inspect_scout._view._csp import read_content_security_policy
from inspect_scout._view.types import ViewConfig
from upath import UPath

from tests.helpers import temp_active_scans_store

LOGS_DIR = Path(__file__).parent.parent / "recorder" / "logs"


def _decompress(path: Path) -> bytes:
    return zstandard.ZstdDecompressor().decompress(
        path.read_bytes(), max_output_size=500_000_000
    )


class TestMergeInfoIntoPayload:
    def test_merges_into_object_with_keys(self) -> None:
        merged = _merge_info_into_payload(b'{"a":1}', b'{"messages":[]}')
        assert json.loads(merged) == {"info": {"a": 1}, "messages": []}

    def test_merges_into_empty_object(self) -> None:
        merged = _merge_info_into_payload(b'{"a":1}', b"  {}  ")
        assert json.loads(merged) == {"info": {"a": 1}}

    def test_rejects_non_object_payload(self) -> None:
        with pytest.raises(ValueError):
            _merge_info_into_payload(b'{"a":1}', b"[1,2]")


class TestSortKey:
    def test_follows_the_bundle_value_order(self) -> None:
        # nulls and NaN, then numbers, then text by code point: strings as-is,
        # booleans as true/false, objects and arrays as json.dumps text.
        values: list[object] = [
            "b",
            {"k": "\u00e9"},
            '{"k": "z"}',
            {"k": 1},
            '{"k":0}',
            True,
            2,
            float("nan"),
            "a",
            None,
            [1, 2],
            False,
            1.5,
            "\U0001f600",
            "\uff5e",
        ]
        ordered = sorted(values, key=_sort_key)
        assert ordered[0] is None or ordered[1] is None
        assert all(v is None or v != v for v in ordered[:2])  # None and NaN
        assert ordered[2:] == [
            1.5,
            2,
            [1, 2],  # "[1, 2]"
            "a",
            "b",
            False,
            True,
            {"k": "\u00e9"},  # '{"k": "\\u00e9"}'
            '{"k": "z"}',
            {"k": 1},  # '{"k": 1}'
            '{"k":0}',
            "\uff5e",  # code point order: U+FF5E before U+1F600
            "\U0001f600",
        ]


class TestWriteCatalog:
    def test_orders_ties_by_id(self, tmp_path: Path) -> None:
        rows = [{"transcript_id": tid, "date": "2026-01-01"} for tid in ["c", "a", "b"]]
        manifest = _write_catalog(
            rows,
            api_dir=tmp_path,
            section="transcripts",
            dir_uri="/transcripts",
            id_column="transcript_id",
            order_column="date",
            order_direction="DESC",
            shard_size=10,
        )
        shard = json.loads(_decompress(tmp_path / manifest["shards"][0]["path"]))
        assert [r["transcript_id"] for r in shard] == ["a", "b", "c"]

    def test_shards_sorted_with_stats(self, tmp_path: Path) -> None:
        rows = [
            {"transcript_id": f"t{i}", "date": f"2026-01-{i + 1:02d}", "model": "m"}
            for i in reversed(range(5))
        ]
        manifest = _write_catalog(
            rows,
            api_dir=tmp_path,
            section="transcripts",
            dir_uri="/transcripts",
            id_column="transcript_id",
            order_column="date",
            order_direction="DESC",
            shard_size=2,
        )

        assert manifest["row_count"] == 5
        assert manifest["default_order"] == {"column": "date", "direction": "DESC"}
        assert [s["row_count"] for s in manifest["shards"]] == [2, 2, 1]
        # globally sorted ascending with contiguous min/max ranges
        assert [(s["min"], s["max"]) for s in manifest["shards"]] == [
            ("2026-01-01", "2026-01-02"),
            ("2026-01-03", "2026-01-04"),
            ("2026-01-05", "2026-01-05"),
        ]
        shard0 = json.loads(_decompress(tmp_path / manifest["shards"][0]["path"]))
        assert [r["transcript_id"] for r in shard0] == ["t0", "t1"]

        columns = json.loads((tmp_path / manifest["column_values"]).read_text())
        assert columns["model"] == ["m"]

    def test_empty_catalog(self, tmp_path: Path) -> None:
        manifest = _write_catalog(
            [],
            api_dir=tmp_path,
            section="scans",
            dir_uri="/scans",
            id_column="scan_id",
            order_column="timestamp",
            order_direction="DESC",
            shard_size=2,
        )
        assert manifest["row_count"] == 0
        assert manifest["shards"] == []
        assert "column_values" not in manifest


class TestCollectColumnValues:
    def test_drops_non_scalar_and_high_cardinality_columns(self) -> None:
        rows = [
            {"model": "m1", "metadata": {"k": i}, "uuid": str(i)} for i in range(1500)
        ]
        values = _collect_column_values(rows)
        assert values["model"] == ["m1"]
        assert "metadata" not in values  # non-scalar
        assert "uuid" not in values  # cardinality > cap


@pytest.mark.asyncio
async def test_bundle_view_end_to_end(tmp_path: Path) -> None:
    """Bundle the fixture eval logs and verify the v1 layout invariants."""
    output_dir = tmp_path / "bundle"
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    with chdir(str(project_dir)):
        await bundle_view(
            config=ViewConfig(transcripts_cli=str(LOGS_DIR)),
            output_dir=output_dir,
            shard_size=100,
        )

    api = output_dir / "api"
    manifest = json.loads((api / "manifest.json").read_text())
    assert manifest["format"] == BUNDLE_FORMAT
    assert manifest["version"] == BUNDLE_VERSION

    transcripts = manifest["transcripts"]
    assert transcripts["dir"] == "file:///transcripts"
    assert transcripts["id_column"] == "transcript_id"
    assert transcripts["default_order"] == {"column": "date", "direction": "DESC"}
    assert transcripts["row_count"] > 0
    assert (
        sum(s["row_count"] for s in transcripts["shards"]) == (transcripts["row_count"])
    )

    # shards are globally sorted ascending by date with correct stats
    all_dates: list[str] = []
    for shard in transcripts["shards"]:
        rows = json.loads(_decompress(api / shard["path"]))
        dates = [r["date"] for r in rows]
        assert shard["min"] == dates[0]
        assert shard["max"] == dates[-1]
        all_dates.extend(dates)
    assert all_dates == sorted(all_dates)

    # every catalog row has a decodable item file with info merged in
    first_shard = json.loads(_decompress(api / transcripts["shards"][0]["path"]))
    row = first_shard[0]
    item = json.loads(
        _decompress(api / "transcripts" / "items" / f"{row['transcript_id']}.json.zst")
    )
    assert item["info"]["transcript_id"] == row["transcript_id"]
    assert "messages" in item and "events" in item

    # boot tag injected before </head>, and no executable inline script
    index_html = (output_dir / "index.html").read_text()
    assert '<script id="scout_context" type="application/json">' in index_html
    assert index_html.index("scout_context") < index_html.index("</head>")
    assert "__SCOUT_STATIC_BUNDLE__" not in index_html

    # the viewer's CSP is the first child of <head>, so static hosts that
    # ignore content-security-policy.json still apply it
    policy = read_content_security_policy(output_dir)
    assert policy is not None
    head = re.search(r"<head[^>]*>\s*(<[^>]*>)", index_html)
    assert head is not None
    assert head.group(1) == (
        '<meta http-equiv="Content-Security-Policy" content="'
        + html.escape(policy, quote=False).replace('"', "&quot;")
        + '" />'
    )

    # scans section present (empty for this fixture project)
    assert manifest["scans"]["row_count"] == 0


class TestForce:
    async def _bundle(self, project: Path, output: Path, force: bool) -> None:
        with chdir(str(project)):
            await bundle_view(
                config=ViewConfig(transcripts_cli=str(project / "transcripts")),
                output_dir=output,
                force=force,
            )

    @pytest.fixture
    def project(self, tmp_path: Path) -> Path:
        project = tmp_path / "project"
        (project / "transcripts").mkdir(parents=True)
        return project

    @pytest.mark.asyncio
    async def test_existing_dir_needs_force(
        self, project: Path, tmp_path: Path
    ) -> None:
        output = tmp_path / "out"
        output.mkdir()
        with pytest.raises(BundleOutputError, match="--force"):
            await self._bundle(project, output, force=False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("existing", ["empty", "bundle"])
    async def test_force_replaces_empty_dir_or_previous_bundle(
        self, project: Path, tmp_path: Path, existing: str
    ) -> None:
        output = tmp_path / "out"
        output.mkdir()
        if existing == "bundle":
            await self._bundle(project, output, force=True)
            (output / "api" / "stale.json").write_text("old")

        await self._bundle(project, output, force=True)

        assert (output / "api" / "manifest.json").exists()
        assert not (output / "api" / "stale.json").exists()

    @pytest.mark.asyncio
    async def test_failed_rebundle_keeps_the_previous_bundle(
        self, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import inspect_scout._view._bundle as bundle_module

        output = tmp_path / "out"
        await self._bundle(project, output, force=False)
        manifest = (output / "api" / "manifest.json").read_text()

        async def broken_scans(**_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("scan read failed")

        monkeypatch.setattr(bundle_module, "_bundle_scans", broken_scans)
        with pytest.raises(RuntimeError, match="scan read failed"):
            await self._bundle(project, output, force=True)

        assert (output / "api" / "manifest.json").read_text() == manifest
        assert sorted(p.name for p in tmp_path.iterdir()) == ["out", "project"]

    @pytest.mark.asyncio
    async def test_a_concurrent_build_cannot_take_the_destination(
        self, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import inspect_scout._view._bundle as bundle_module

        output = tmp_path / "out"
        real_write_bundle = bundle_module._write_bundle
        second_build: list[BaseException] = []

        async def racing_write_bundle(*args: Any, **kwargs: Any) -> dict[str, Any]:
            manifest = await real_write_bundle(*args, **kwargs)
            monkeypatch.setattr(bundle_module, "_write_bundle", real_write_bundle)
            try:
                await self._bundle(project, output, force=False)
            except BundleOutputError as ex:
                second_build.append(ex)
            return manifest

        monkeypatch.setattr(bundle_module, "_write_bundle", racing_write_bundle)
        await self._bundle(project, output, force=False)

        assert len(second_build) == 1
        assert (output / "api" / "manifest.json").exists()

    @pytest.mark.asyncio
    async def test_failed_swap_keeps_the_previous_bundle(
        self, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = tmp_path / "out"
        await self._bundle(project, output, force=False)
        manifest = (output / "api" / "manifest.json").read_text()

        real_rename = Path.rename

        def failing_rename(self: Path, target: Any) -> Path:
            if self.name.startswith(".out.partial-"):
                raise OSError("cross-device link")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", failing_rename)
        with pytest.raises(BundleOutputError, match="cross-device"):
            await self._bundle(project, output, force=True)

        assert (output / "api" / "manifest.json").read_text() == manifest
        assert sorted(p.name for p in tmp_path.iterdir()) == ["out", "project"]

    @pytest.mark.asyncio
    async def test_keeps_files_written_into_a_claimed_destination(
        self, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import inspect_scout._view._bundle as bundle_module

        output = tmp_path / "out"
        real_write_bundle = bundle_module._write_bundle

        async def racing_write_bundle(*args: Any, **kwargs: Any) -> dict[str, Any]:
            manifest = await real_write_bundle(*args, **kwargs)
            (output / "other.txt").write_text("another process")
            return manifest

        monkeypatch.setattr(bundle_module, "_write_bundle", racing_write_bundle)
        with pytest.raises(BundleOutputError, match="not empty"):
            await self._bundle(project, output, force=False)
        assert (output / "other.txt").read_text() == "another process"

    @pytest.mark.asyncio
    async def test_force_keeps_files_a_bundle_does_not_write(
        self, project: Path, tmp_path: Path
    ) -> None:
        output = tmp_path / "pages"
        await self._bundle(project, output, force=False)
        (output / ".git").mkdir()
        (output / "CNAME").write_text("scout.example")

        with pytest.raises(BundleOutputError, match="CNAME"):
            await self._bundle(project, output, force=True)
        assert (output / "CNAME").read_text() == "scout.example"
        assert (output / ".git").is_dir()

    @pytest.mark.asyncio
    async def test_force_protects_sources_given_as_local_uris(
        self, project: Path, tmp_path: Path
    ) -> None:
        output = project
        (output / "api").mkdir()
        (output / "api" / "manifest.json").write_text(
            json.dumps({"format": BUNDLE_FORMAT, "version": BUNDLE_VERSION})
        )
        with chdir(str(tmp_path)), pytest.raises(BundleOutputError, match="contains"):
            await bundle_view(
                config=ViewConfig(transcripts_cli=f"local://{project / 'transcripts'}"),
                output_dir=output,
                force=True,
            )
        assert (project / "transcripts").is_dir()

    @pytest.mark.asyncio
    async def test_force_refuses_dir_that_is_not_a_bundle(
        self, project: Path, tmp_path: Path
    ) -> None:
        output = tmp_path / "home"
        output.mkdir()
        (output / "notes.txt").write_text("keep me")

        with pytest.raises(BundleOutputError, match="not a Scout bundle"):
            await self._bundle(project, output, force=True)
        assert (output / "notes.txt").read_text() == "keep me"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("target", ["project", "transcripts", "parent"])
    async def test_force_refuses_dir_holding_bundle_sources(
        self, project: Path, tmp_path: Path, target: str
    ) -> None:
        output = {
            "project": project,
            "transcripts": project / "transcripts",
            "parent": tmp_path,
        }[target]
        # Even a directory that looks like a previous bundle is kept.
        (output / "api").mkdir()
        (output / "api" / "manifest.json").write_text(
            json.dumps({"format": BUNDLE_FORMAT, "version": BUNDLE_VERSION})
        )

        with pytest.raises(BundleOutputError, match="contains"):
            await self._bundle(project, output, force=True)
        assert (project / "transcripts").is_dir()


OLD_SCAN_DIR = Path(__file__).parent.parent / "recorder" / "scans"


@scanner(name="bundle_test_scanner", messages="all")
def bundle_test_scanner() -> Scanner[Transcript]:
    async def scan_transcript(transcript: Transcript) -> Result:
        return Result(value=len(transcript.messages), explanation="counted")

    return scan_transcript


@pytest.fixture(scope="module")
def recorded_scan(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A scan written by this version of Scout (with uuid and heavy columns)."""
    scans = tmp_path_factory.mktemp("recorded")
    with temp_active_scans_store():
        status = scan(
            scanners=[bundle_test_scanner()],
            transcripts=transcripts_from(LOGS_DIR),
            scans=str(scans),
            limit=3,
            max_processes=1,
            display="none",
            model="mockllm/model",
            model_base_url="https://scan-secret-proxy.example",
            model_args={"api_key": "sk-scan-secret"},
            model_config=GenerateConfig(
                extra_headers={"Authorization": "Bearer sk-genconfig-secret"}
            ),
        )
    assert status.complete
    return Path(UPath(status.location).path)


def _scan_project(tmp_path: Path, recorded_scan: Path) -> Path:
    """A project with a current scan and an older one (no uuid column), nested."""
    project = tmp_path / "project"
    (project / "transcripts").mkdir(parents=True)
    group = project / "scans" / "group"
    shutil.copytree(recorded_scan, group / recorded_scan.name)
    for old in OLD_SCAN_DIR.iterdir():
        shutil.copytree(old, group / old.name)
    return project


def _key(relative: str) -> str:
    return base64.urlsafe_b64encode(relative.encode()).rstrip(b"=").decode()


class TestScans:
    @pytest.mark.asyncio
    async def test_reference_detail_explains_missing_input(
        self, tmp_path: Path, recorded_scan: Path
    ) -> None:
        project = _scan_project(tmp_path, recorded_scan)
        scan_dir = project / "scans" / "group" / recorded_scan.name
        parquet = scan_dir / "bundle_test_scanner.parquet"
        table = pq.read_table(parquet, partitioning=None)
        ref, copied, _ = table.column("uuid").to_pylist()

        async def details(output: str) -> Path:
            with chdir(str(project)):
                await bundle_view(
                    config=ViewConfig(
                        transcripts_cli="./transcripts", scans_cli="./scans"
                    ),
                    output_dir=tmp_path / output,
                )
            return (
                tmp_path
                / output
                / "api"
                / "scans"
                / "items"
                / _key(f"group/{recorded_scan.name}")
                / "details"
                / "bundle_test_scanner"
            )

        before = await details("before")
        for name, value in (
            ("input_storage", "reference"),
            ("transcript_source_uri", str(tmp_path / "missing.eval")),
        ):
            index = table.schema.get_field_index(name)
            assert index >= 0
            column = table.column(name).to_pylist()
            column[0] = value
            table = table.set_column(
                index, name, pa.array(column, type=table.schema.field(index).type)
            )
        pq.write_table(table, parquet)
        after = await details("after")
        assert (before / f"{copied}.json.zst").read_bytes() == (
            after / f"{copied}.json.zst"
        ).read_bytes()
        detail = json.loads(_decompress(after / f"{ref}.json.zst"))
        assert detail["input_storage"] == "reference"
        assert detail["input"] is None and detail["input_data"] is None
        assert detail["input_error"] == {
            "reason": "not_resolved",
            "message": "This bundle does not include the referenced input.",
        }
        assert isinstance(detail["scan_events"], list)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("spelling", ["relative", "absolute"])
    async def test_nested_scans_are_keyed_by_path_relative_to_scans_dir(
        self, tmp_path: Path, recorded_scan: Path, spelling: str
    ) -> None:
        project = _scan_project(tmp_path, recorded_scan)
        scans = "./scans" if spelling == "relative" else str(project / "scans")

        with chdir(str(project)):
            await bundle_view(
                config=ViewConfig(transcripts_cli="./transcripts", scans_cli=scans),
                output_dir=tmp_path / "out",
            )

        api = tmp_path / "out" / "api"
        manifest = json.loads((api / "manifest.json").read_text())
        assert manifest["scans"]["row_count"] == 2
        items = api / "scans" / "items"
        assert sorted(p.name for p in items.iterdir()) == sorted(
            _key(f"group/{name}")
            for name in [recorded_scan.name, *(p.name for p in OLD_SCAN_DIR.iterdir())]
        )

    @pytest.mark.asyncio
    async def test_scan_items_hold_status_dataframes_and_details(
        self, tmp_path: Path, recorded_scan: Path
    ) -> None:
        project = _scan_project(tmp_path, recorded_scan)
        with chdir(str(project)):
            await bundle_view(
                config=ViewConfig(transcripts_cli="./transcripts", scans_cli="./scans"),
                output_dir=tmp_path / "out",
            )
        items = tmp_path / "out" / "api" / "scans" / "items"

        # current scan: dataframe without heavy columns, one detail per row
        item = items / _key(f"group/{recorded_scan.name}")
        status = json.loads((item / "status.json").read_text())
        assert status["complete"] is True
        # like the live API, a bundle leaves out the flag that describes a scan call
        assert "interrupted" not in status
        frame = _read_arrow(item / "scanners" / "bundle_test_scanner.arrow")
        assert frame.num_rows == 3
        assert "input" not in frame.column_names
        assert "scan_events" not in frame.column_names
        details = item / "details" / "bundle_test_scanner"
        assert sorted(p.name for p in details.iterdir()) == sorted(
            f"{uuid}.json.zst" for uuid in frame.column("uuid").to_pylist()
        )
        detail = json.loads(_decompress(next(details.iterdir())))
        assert set(detail) == {"input", "input_type", "input_data", "scan_events"}
        assert detail["input_type"] == "transcript"
        assert isinstance(detail["scan_events"], list)

        # older scan without a uuid column: dataframes, no details
        old = OLD_SCAN_DIR.iterdir().__next__().name
        item = items / _key(f"group/{old}")
        assert (item / "status.json").exists()
        assert _read_arrow(item / "scanners" / "word_counter.arrow").num_rows == 216
        assert not (item / "details").exists()

    @pytest.mark.asyncio
    async def test_scan_timestamps_keep_the_scan_store_text(
        self, tmp_path: Path, recorded_scan: Path
    ) -> None:
        project = _scan_project(tmp_path, recorded_scan)
        old = next((project / "scans" / "group").glob("scan_id=Jzv*")) / "_scan.json"
        spec = json.loads(old.read_text())
        spec["timestamp"] = "2025-01-01T00:00:00+00:00"
        old.write_text(json.dumps(spec))

        with chdir(str(project)):
            await bundle_view(
                config=ViewConfig(transcripts_cli="./transcripts", scans_cli="./scans"),
                output_dir=tmp_path / "out",
            )

        api = tmp_path / "out" / "api"
        scans = json.loads((api / "manifest.json").read_text())["scans"]
        rows = json.loads(_decompress(api / scans["shards"][0]["path"]))
        assert "2025-01-01T00:00:00+00:00" in [row["timestamp"] for row in rows]
        assert scans["shards"][0]["min"] == "2025-01-01T00:00:00+00:00"

    @pytest.mark.asyncio
    async def test_max_details_caps_details_per_scanner(
        self, tmp_path: Path, recorded_scan: Path
    ) -> None:
        project = _scan_project(tmp_path, recorded_scan)
        with chdir(str(project)):
            await bundle_view(
                config=ViewConfig(transcripts_cli="./transcripts", scans_cli="./scans"),
                output_dir=tmp_path / "out",
                max_details=1,
            )
        details = (
            tmp_path
            / "out"
            / "api"
            / "scans"
            / "items"
            / _key(f"group/{recorded_scan.name}")
            / "details"
            / "bundle_test_scanner"
        )
        assert len(list(details.iterdir())) == 1

    @pytest.mark.asyncio
    async def test_scan_read_failures_propagate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import inspect_scout._scanjobs as scanjobs

        async def broken_scan_jobs_view(_scans_dir: str) -> None:
            raise PermissionError("scan index unreadable")

        monkeypatch.setattr(scanjobs, "scan_jobs_view", broken_scan_jobs_view)
        project = tmp_path / "project"
        (project / "transcripts").mkdir(parents=True)

        with chdir(str(project)), pytest.raises(PermissionError):
            await bundle_view(
                config=ViewConfig(transcripts_cli="./transcripts"),
                output_dir=tmp_path / "out",
            )


def _read_arrow(path: Path) -> pa.Table:
    with pa_ipc.open_stream(path.read_bytes()) as reader:
        return reader.read_all()


@pytest.mark.asyncio
async def test_bundle_view_applies_the_project_filter(tmp_path: Path) -> None:
    """Transcripts the project filter hides aren't listed or published as items.

    Scan results aren't filtered, as in live ``scout view``.
    """
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "scout.yaml").write_text(
        f"transcripts: {LOGS_DIR}\nfilter: task_set = 'security_guide'\n"
    )

    with chdir(str(project_dir)):
        await bundle_view(config=ViewConfig(), output_dir=tmp_path / "out")

    api = tmp_path / "out" / "api"
    transcripts = json.loads((api / "manifest.json").read_text())["transcripts"]
    rows = [
        row
        for shard in transcripts["shards"]
        for row in json.loads(_decompress(api / shard["path"]))
    ]
    assert transcripts["row_count"] == len(rows) > 0
    assert {row["task_set"] for row in rows} == {"security_guide"}
    columns = json.loads((api / transcripts["column_values"]).read_text())
    assert columns["task_set"] == ["security_guide"]
    items = sorted(p.name for p in (api / "transcripts" / "items").iterdir())
    assert items == sorted(f"{row['transcript_id']}.json.zst" for row in rows)


def _all_bundle_text(bundle: Path) -> str:
    """Every file in a bundle's api/ directory, decompressed, as text."""
    parts: list[str] = []
    for path in (bundle / "api").rglob("*"):
        if path.suffix == ".arrow":
            parts.append(json.dumps(_read_arrow(path).to_pylist(), default=str))
        elif path.is_file():
            data = path.read_bytes()
            if path.suffix == ".zst":
                data = _decompress(path)
            parts.append(data.decode(errors="replace"))
    return "\n".join(parts)


@pytest.mark.asyncio
async def test_bundle_view_leaves_out_model_credentials(
    tmp_path: Path, recorded_scan: Path
) -> None:
    project_dir = _scan_project(tmp_path, recorded_scan)
    _write_job_scan(
        project_dir / "scans",
        scan_file="job.py",
        transcripts_location="./transcripts",
        model_header="Bearer sk-param-secret",
    )
    (project_dir / "scout.yaml").write_text(
        "transcripts: ./transcripts\n"
        "filter: task_set = 'x'\n"
        "model: openai/gpt-4o\n"
        "model_base_url: https://secret-proxy.example\n"
        "model_args:\n  api_key: sk-bundle-secret\n"
    )

    with chdir(str(project_dir)):
        await bundle_view(config=ViewConfig(), output_dir=tmp_path / "out")

    text = _all_bundle_text(tmp_path / "out")
    assert (
        json.loads((tmp_path / "out" / "api" / "manifest.json").read_text())["scans"][
            "row_count"
        ]
        == 3
    )
    assert "mockllm/model" in text
    assert "openai/gpt-4o" in text
    for secret in [
        "sk-bundle-secret",
        "secret-proxy",
        "sk-scan-secret",
        "sk-param-secret",
        "sk-genconfig-secret",
    ]:
        assert secret not in text
    config = json.loads((tmp_path / "out" / "api" / "config.json").read_text())
    assert config["filter"] == "task_set = 'x'"
    assert not (tmp_path / "out" / "api" / "project-config.json").exists()
    # Registered scanners' defaults only feed Run Scan, which a bundle hides.
    assert not (tmp_path / "out" / "api" / "scanners.json").exists()


@pytest.mark.asyncio
async def test_bundle_view_reads_scans_under_a_path_with_spaces(
    tmp_path: Path, recorded_scan: Path
) -> None:
    project = _scan_project(tmp_path / "my proj", recorded_scan)

    with chdir(str(project)):
        await bundle_view(
            config=ViewConfig(transcripts_cli="./transcripts", scans_cli="./scans"),
            output_dir=tmp_path / "out",
        )

    items = tmp_path / "out" / "api" / "scans" / "items"
    assert sorted(p.name for p in items.iterdir()) == sorted(
        _key(f"group/{name}")
        for name in [recorded_scan.name, *(p.name for p in OLD_SCAN_DIR.iterdir())]
    )


@pytest.mark.asyncio
async def test_bundle_view_reads_scans_through_a_symlink(
    tmp_path: Path, recorded_scan: Path
) -> None:
    project = _scan_project(tmp_path, recorded_scan)
    (project / "scans").rename(tmp_path / "real-scans")
    (project / "scans").symlink_to(tmp_path / "real-scans")

    with chdir(str(project)):
        await bundle_view(
            config=ViewConfig(transcripts_cli="./transcripts", scans_cli="./scans"),
            output_dir=tmp_path / "out",
        )

    items = tmp_path / "out" / "api" / "scans" / "items"
    assert _key(f"group/{recorded_scan.name}") in [p.name for p in items.iterdir()]


@pytest.mark.asyncio
async def test_bundle_view_rejects_scan_row_ids_that_are_not_file_names(
    tmp_path: Path, recorded_scan: Path
) -> None:
    import pyarrow.parquet as pq

    project = _scan_project(tmp_path, recorded_scan)
    parquet = (
        project
        / "scans"
        / "group"
        / recorded_scan.name
        / ("bundle_test_scanner.parquet")
    )
    table = pq.read_table(parquet)
    uuids = ["../../../../escaped", *table.column("uuid").to_pylist()[1:]]
    table = table.set_column(
        table.schema.get_field_index("uuid"), "uuid", pa.array(uuids)
    )
    pq.write_table(table, parquet)

    with chdir(str(project)), pytest.raises(ValueError, match="escaped"):
        await bundle_view(
            config=ViewConfig(transcripts_cli="./transcripts", scans_cli="./scans"),
            output_dir=tmp_path / "out",
        )
    assert not list(tmp_path.rglob("escaped*"))


@pytest.mark.asyncio
async def test_bundle_view_fails_when_a_transcript_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect_scout._view._bundle as bundle_module

    real_write = bundle_module._write_transcript_item
    calls = 0

    async def flaky_write(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise FileNotFoundError("log removed mid-bundle")
        await real_write(*args, **kwargs)

    monkeypatch.setattr(bundle_module, "_write_transcript_item", flaky_write)
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    with chdir(str(project_dir)), pytest.raises(FileNotFoundError):
        await bundle_view(
            config=ViewConfig(transcripts_cli=str(LOGS_DIR)),
            output_dir=tmp_path / "out",
        )
    assert not (tmp_path / "out").exists()


@pytest.mark.asyncio
async def test_bundle_view_lists_a_repeated_transcript_with_one_item(
    tmp_path: Path,
) -> None:
    """A log and its retry can hold the same sample; both rows list, as live."""
    log = next(LOGS_DIR.glob("*.eval"))
    transcripts = tmp_path / "project" / "transcripts"
    for copy in ["a", "b"]:
        (transcripts / copy).mkdir(parents=True)
        shutil.copy(log, transcripts / copy / log.name)

    with chdir(str(tmp_path / "project")):
        await bundle_view(
            config=ViewConfig(transcripts_cli="./transcripts"),
            output_dir=tmp_path / "out",
        )

    api = tmp_path / "out" / "api"
    catalog = json.loads((api / "manifest.json").read_text())["transcripts"]
    items = list((api / "transcripts" / "items").iterdir())
    assert catalog["row_count"] == 2 * len(items) > 0


class TestCollectColumnValuesTypes:
    def test_keeps_booleans_apart_from_equal_numbers(self) -> None:
        rows = [{"score": v} for v in [1, True, 0, False, 1.0, "true", "1"]]
        assert _collect_column_values(rows)["score"] == [
            0,
            1,
            "1",
            False,
            "true",
            True,
        ]


# Detail-file `input` keys holding transcript content, which isn't rewritten.
_CONTENT_KEYS = {"messages", "events", "timelines"}


def _bundle_strings(api: Path) -> Iterator[tuple[str, str]]:
    """(file, value) for every string a bundle publishes outside content."""

    def walk(file: str, value: object) -> Iterator[tuple[str, str]]:
        if isinstance(value, dict):
            for v in value.values():
                yield from walk(file, v)
        elif isinstance(value, list):
            for v in value:
                yield from walk(file, v)
        elif isinstance(value, str):
            yield file, value

    for path in sorted(api.rglob("*")):
        rel = str(path.relative_to(api))
        if path.suffix == ".arrow":
            table = _read_arrow(path)
            for name in table.column_names:
                yield from walk(f"{rel}:{name}", table.column(name).to_pylist())
        elif path.is_file():
            data = path.read_bytes()
            value = json.loads(_decompress(path) if path.suffix == ".zst" else data)
            if "/transcripts/items/" in f"/{rel}":
                value = value["info"]
            elif "/details/" in rel:
                value = {
                    **value,
                    "input": {
                        k: v
                        for k, v in value["input"].items()
                        if k not in _CONTENT_KEYS
                    },
                }
            yield from walk(rel, value)


@pytest.mark.asyncio
async def test_bundle_view_leaves_out_build_machine_paths(
    tmp_path: Path, recorded_scan: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A home directory holding the project but not this repo, wherever the
    # machine keeps them.
    monkeypatch.setenv("HOME", str(tmp_path))
    project = _scan_project(tmp_path / "my proj", recorded_scan)
    shutil.rmtree(project / "transcripts")
    shutil.copytree(LOGS_DIR, project / "transcripts")
    _write_job_scan(
        project / "scans" / "jobs",
        scan_file=str(tmp_path / "elsewhere" / "job.py"),
        transcripts_location=str(tmp_path / "elsewhere" / "db"),
    )

    with chdir(str(project)):
        await bundle_view(config=ViewConfig(), output_dir=tmp_path / "out")

    api = tmp_path / "out" / "api"
    # The recorded scan's scanner file and transcripts live in this repo,
    # outside the project.
    repo = str(Path(__file__).resolve().parents[2])
    leaks = {
        str(tmp_path),
        str(tmp_path.resolve()),
        str(Path.home()),
        quote(str(tmp_path.resolve())),
        repo,
    }
    found = [
        (file, value)
        for file, value in _bundle_strings(api)
        if any(leak in value for leak in leaks)
    ]
    assert found == []

    config = json.loads((api / "config.json").read_text())
    assert config["project_dir"] == "file:///project"
    assert config["home_dir"] == "file:///home"
    assert config["transcripts"]["dir"] == "file:///transcripts"
    assert config["scans"]["dir"] == "file:///scans"
    # The recorded scan read transcripts from this repo, outside every root.
    detail = next((api / "scans" / "items").glob("*/details/*/*.json.zst"))
    source_uri = json.loads(_decompress(detail))["input"]["source_uri"]
    assert re.fullmatch(r"/external/[^/]+\.eval", source_uri), source_uri

    # Each scan opens: the viewer keys an item by toRelativePath(location,
    # scans.dir), which strips the dir's file:// and the dir itself.
    scans = json.loads((api / "manifest.json").read_text())["scans"]
    rows = json.loads(_decompress(api / scans["shards"][0]["path"]))
    base = config["scans"]["dir"].removeprefix("file://") + "/"
    items = {p.name for p in (api / "scans" / "items").iterdir()}
    assert len(rows) == 3
    for row in rows:
        assert row["location"].startswith(base)
        assert _key(row["location"][len(base) :]) in items


def _write_job_scan(
    scans: Path,
    scan_file: str,
    transcripts_location: str,
    model_header: str = "Bearer none",
) -> None:
    """A scan run from a job file against a transcript database.

    Its scanner and job arguments hold a model whose config carries
    ``model_header`` as an Authorization header.
    """
    from inspect_scout._recorder.summary import Summary
    from inspect_scout._scanspec import ScannerSpec, ScanSpec, ScanTranscripts

    # How the registry records a model passed to a scanner.
    model = {
        "model": "openai/gpt-4o",
        "config": {"extra_headers": {"Authorization": model_header}},
        "base_url": None,
        "model_args": {},
    }
    spec = ScanSpec(
        scan_id="job-scan",
        scan_name="job",
        scan_file=scan_file,
        transcripts=ScanTranscripts(type="database", location=transcripts_location),
        scanners={"refusal": ScannerSpec(name="refusal", params={"model": model})},
        scan_args={"judge": model},
    )
    scan_dir = scans / f"scan_id={spec.scan_id}"
    scan_dir.mkdir(parents=True)
    (scan_dir / "_scan.json").write_text(spec.model_dump_json())
    summary = Summary(scanners=["refusal"])
    summary.complete = True
    (scan_dir / "_summary.json").write_text(summary.model_dump_json())


class TestPathRewriter:
    @pytest.fixture
    def paths(self, tmp_path: Path) -> tuple[Any, str]:
        from inspect_scout._view._bundle import _PathRewriter

        home = tmp_path / "home dir"
        project = home / "proj"
        return (
            _PathRewriter(
                [
                    (project / "scans", "/scans"),
                    (project / "transcripts", "/transcripts"),
                    (project, "/project"),
                    (home, "/home"),
                ]
            ),
            str(home.resolve()),
        )

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("{h}/proj/scans/group/scan_id=x", "/scans/group/scan_id=x"),
            ("file://{q}/proj/transcripts/a.eval", "file:///transcripts/a.eval"),
            ("{h}/proj", "/project"),
            ("{h}/project-2/a b.eval", "/home/project-2/a b.eval"),
            ("file://{q}/project-2/a%20b.eval", "file:///home/project-2/a%20b.eval"),
            ("/elsewhere/logs/a.eval", "/external/a.eval"),
            ("file:///elsewhere/logs/a.eval", "file:///external/a.eval"),
            ("s3://bucket{h}/proj/a.eval", "s3://bucket{h}/proj/a.eval"),
            ("local://{h}/proj/scans/x", "local:///scans/x"),
            ("scanners/rubric.py", "scanners/rubric.py"),
        ],
    )
    def test_location(self, paths: tuple[Any, str], value: str, expected: str) -> None:
        rewriter, home = paths
        quoted = quote(home)
        assert rewriter.location(value.format(h=home, q=quoted)) == expected.format(
            h=home, q=quoted
        )

    @pytest.mark.parametrize(
        "value,expected",
        [
            (
                'File "{h}/proj/scanners.py", line 3',
                'File "/project/scanners.py", line 3',
            ),
            ("see file://{q}/proj/a.py:4", "see file:///project/a.py:4"),
            ("s3://bucket{h}/proj/x", "s3://bucket{h}/proj/x"),
            ("/mnt/backup{h}/notes.txt", "/mnt/backup{h}/notes.txt"),
            ("cwd is /tmp", "cwd is /tmp"),
            (
                'File "/elsewhere/lib/x.py", line 3, in f',
                'File "/external/x.py", line 3, in f',
            ),
            ('File "{h}/proj/a.py", line 1', 'File "/project/a.py", line 1'),
        ],
    )
    def test_text(self, paths: tuple[Any, str], value: str, expected: str) -> None:
        rewriter, home = paths
        quoted = quote(home)
        assert rewriter.text(value.format(h=home, q=quoted)) == expected.format(
            h=home, q=quoted
        )

    def test_only_transcript_inputs_are_rewritten(self, paths: tuple[Any, str]) -> None:
        rewriter, home = paths
        message = json.dumps({"role": "tool", "content": f"{home}/proj"})
        assert rewriter.transcript_input("message", message) == message
        transcript = json.dumps(
            {
                "source_uri": f"{home}/proj/transcripts/a.eval",
                "messages": [{"content": f"{home}/proj"}],
            }
        )
        assert json.loads(rewriter.transcript_input("transcript", transcript)) == {
            "source_uri": "/transcripts/a.eval",
            "messages": [{"content": f"{home}/proj"}],
        }


def test_dataframe_metadata_rewrites_only_the_log(tmp_path: Path) -> None:
    from inspect_scout._view._bundle import _PathRewriter

    project = tmp_path / "proj"
    log = f"{project}/transcripts/a.eval"
    metadata = json.dumps({"log": log, "copy": log}, separators=(",", ":"))
    batch = pa.RecordBatch.from_pydict({"transcript_metadata": [metadata, None]})

    rewritten = _PathRewriter([(project, "/project")]).batch(batch)

    assert rewritten.column("transcript_metadata").to_pylist() == [
        json.dumps(
            {"log": "/project/transcripts/a.eval", "copy": log}, separators=(",", ":")
        ),
        None,
    ]


def test_dataframe_scanner_params_keep_only_model_names(tmp_path: Path) -> None:
    from inspect_scout._view._bundle import _PathRewriter

    params = json.dumps(
        {
            "question": "q?",
            "model": {
                "model": "openai/gpt-4o",
                "config": {"extra_headers": {"Authorization": "Bearer sk-x"}},
                "base_url": "https://proxy.example",
                "model_args": {"api_key": "sk-y"},
            },
        }
    )
    batch = pa.RecordBatch.from_pydict({"scanner_params": [params, None]})

    rewritten = _PathRewriter([]).batch(batch).column("scanner_params").to_pylist()

    assert rewritten[1] is None
    assert isinstance(rewritten[0], str)
    assert json.loads(rewritten[0]) == {
        "question": "q?",
        "model": {"model": "openai/gpt-4o"},
    }


@pytest.mark.asyncio
async def test_bundle_view_encodes_scan_paths_in_file_uris(
    tmp_path: Path, recorded_scan: Path
) -> None:
    project = _scan_project(tmp_path, recorded_scan)
    (project / "scans" / "group").rename(project / "scans" / "batch 100%")

    with chdir(str(project)):
        await bundle_view(
            config=ViewConfig(
                transcripts_cli="./transcripts",
                scans_cli=(project / "scans").resolve().as_uri(),
            ),
            output_dir=tmp_path / "out",
        )

    # The viewer decodes a file: location before stripping scans.dir from it.
    api = tmp_path / "out" / "api"
    base = json.loads((api / "config.json").read_text())["scans"]["dir"]
    scans = json.loads((api / "manifest.json").read_text())["scans"]
    rows = json.loads(_decompress(api / scans["shards"][0]["path"]))
    items = {p.name for p in (api / "scans" / "items").iterdir()}
    for row in rows:
        location = row["location"]
        if location.startswith("file://"):
            # decodeURIComponent throws on a "%" that doesn't start an escape.
            assert re.fullmatch(r"(?:[^%]|%[0-9A-Fa-f]{2})*", location), location
            location = unquote(location)
            base_path = unquote(base)
        else:
            base_path = base.removeprefix("file://")
        relative = location.removeprefix(base_path.rstrip("/") + "/")
        assert relative.startswith("batch 100%/"), row["location"]
        assert _key(relative) in items
