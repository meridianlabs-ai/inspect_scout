from pathlib import Path

from inspect_ai import Task, eval_set
from inspect_ai.dataset import Sample
from inspect_scout import grep_scanner, scan_results_df


def test_eval_set_scan(tmp_path: Path) -> None:
    success, _ = eval_set(
        Task(dataset=[Sample(input="hi")]),
        log_dir=str(tmp_path),
        model="mockllm/model",
        scanner=[grep_scanner("Default")],
        display="none",
    )

    assert success
    (scan_dir,) = (tmp_path / "scans").iterdir()
    assert list(scan_results_df(str(scan_dir)).scanners) == ["grep_scanner"]
