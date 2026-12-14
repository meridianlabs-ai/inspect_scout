"""Tests for ScanJob.from_config."""

from pathlib import Path

from inspect_scout._scanjob import ScanJob, scanjob_from_config_file
from inspect_scout._scanjob_config import ScanJobConfig
from inspect_scout._scanspec import Worklist


def test_from_config_with_none_transcripts() -> None:
    """ScanJob.from_config should handle None transcripts without UnboundLocalError."""
    config = ScanJobConfig(
        scanners={},
        transcripts=None,
    )
    job = ScanJob.from_config(config)
    assert job.transcripts is None


def test_from_config_file_with_worklist(tmp_path: Path) -> None:
    config = tmp_path / "job.yaml"
    config.write_text(
        "scanners: {}\nworklist:\n  - scanner: my_scanner\n    transcripts: [t1, t2]\n"
    )
    job = scanjob_from_config_file(config)
    assert job.worklist == [Worklist(scanner="my_scanner", transcripts=["t1", "t2"])]
