"""Tests for `scout scan results`."""

import json
from pathlib import Path
from shutil import copyfile

import pandas as pd
import pytest
from click.testing import CliRunner
from inspect_scout._cli.main import scout

SCAN = (
    Path(__file__).parents[1] / "recorder" / "scans" / "scan_id=JzvEPBFB4aVpCU93FFbiFT"
)


@pytest.mark.parametrize("scanner", [None, "word_counter"])
def test_results_json_groups_rows_by_scanner(scanner: str | None) -> None:
    args = ["scan", "results", str(SCAN), "--json"]
    if scanner:
        args.extend(["--scanner", scanner])
    result = CliRunner().invoke(scout, args)

    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output["location"] == str(SCAN)
    assert output["complete"] is False
    rows = output["scanners"]
    expected = {"message_length": 471, "word_counter": 34}
    if scanner:
        expected = {scanner: expected[scanner]}
    assert rows.keys() == expected.keys()
    transcript = "2CZEXfodrBdbT2sJDevGfs"
    for name, value in expected.items():
        assert len(rows[name]) == 216
        assert not {"input", "input_data", "scan_events"}.intersection(rows[name][0])
        values = {row["transcript_id"]: row["value"] for row in rows[name]}
        assert values[transcript] == value


def test_results_text_for_one_scanner() -> None:
    result = CliRunner().invoke(
        scout, ["scan", "results", str(SCAN), "--scanner", "word_counter"]
    )

    assert result.exit_code == 0, result.output
    assert "word_counter" in result.stdout
    assert "message_length" not in result.stdout
    assert "2CZEXfodrBdbT2sJDevGfs" in result.stdout
    assert "34" in result.stdout.split()


def test_long_answer_is_truncated_only_in_text(tmp_path: Path) -> None:
    copyfile(SCAN / "_scan.json", tmp_path / "_scan.json")
    answer = "x" * 8192
    pd.DataFrame(
        {"transcript_id": range(216), "answer": [answer] + ["short"] * 215}
    ).to_parquet(tmp_path / "word_counter.parquet", index=False)
    runner = CliRunner()
    args = ["scan", "results", str(tmp_path)]

    text = runner.invoke(scout, args)
    assert text.exit_code == 0, text.output
    assert len(text.stdout_bytes) < 32 * 1024
    assert "xxx..." in text.stdout
    assert text.stdout.count("short") == 215

    result = runner.invoke(scout, [*args, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["scanners"]["word_counter"][0]["answer"] == answer


def test_results_clean_control_characters_in_text(tmp_path: Path) -> None:
    copyfile(SCAN / "_scan.json", tmp_path / "_scan.json")
    pd.DataFrame([{"transcript_id": "1", "answer": "hel\x1blo"}]).to_parquet(
        tmp_path / "word\u200b_counter.parquet", index=False
    )
    result = CliRunner().invoke(scout, ["scan", "results", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "word_counter" in result.stdout
    assert "hello" in result.stdout


def test_results_text_without_scanners(tmp_path: Path) -> None:
    copyfile(SCAN / "_scan.json", tmp_path / "_scan.json")
    result = CliRunner().invoke(scout, ["scan", "results", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "No results."


def test_unknown_scanner_is_an_error() -> None:
    result = CliRunner().invoke(
        scout, ["scan", "results", str(SCAN), "--scanner", "missing", "--json"]
    )

    assert result.exit_code == 2
    assert "missing" in result.stderr
    assert not result.stdout


def test_missing_scan_reports_error_on_stderr(tmp_path: Path) -> None:
    result = CliRunner().invoke(scout, ["scan", "results", str(tmp_path), "--json"])

    assert result.exit_code == 1
    assert tmp_path.name in result.stderr
    assert not result.stdout
