"""`dataclasses.replace` on the `Status` subclasses that define their own `__init__`."""

import dataclasses

import pytest
from inspect_scout._recorder.recorder import ScanResultsDF
from inspect_scout._recorder.summary import Summary
from inspect_scout._scanspec import ScanSpec
from inspect_scout._view._api_v2_types import IPCSerializableResults


@pytest.mark.parametrize("results", [ScanResultsDF, IPCSerializableResults])
def test_replace_copies_results_and_keeps_interrupted(
    results: type[ScanResultsDF] | type[IPCSerializableResults],
) -> None:
    spec = ScanSpec(scan_name="test", scanners={})
    status = results(False, spec, "location", Summary(scanners=[]), [], {})
    status.interrupted = True

    copy = dataclasses.replace(status, location="elsewhere")

    assert type(copy) is results
    assert copy.location == "elsewhere"
    assert copy.interrupted
