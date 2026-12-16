"""Tests for POST /startscan."""

from typing import Any
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from inspect_scout._view._api_v2 import v2_api_app

SPAWN = "inspect_scout._view._api_v2_scans._spawn_scan_subprocess"


def _job(role: Any) -> dict[str, Any]:
    return {"scanners": {}, "model_roles": {"grader": role}}


@pytest.mark.parametrize(
    "role, named",
    [
        pytest.param(
            {"model": "mockllm/model", "args": {"api_key": "secret-value"}},
            "args.api_key",
            id="api-key",
        ),
        pytest.param(
            {
                "model": "mockllm/model",
                "config": {"extra_headers": {"X-Api-Key": "secret-value"}},
            },
            "config.extra_headers",
            id="credential-header",
        ),
        pytest.param(
            {"model": "mockllm/model", "base_url": "https://u:secret-value@h/v1"},
            "base_url",
            id="base-url",
        ),
    ],
)
def test_startscan_refuses_role_credentials(role: dict[str, Any], named: str) -> None:
    client = TestClient(v2_api_app())

    with patch(SPAWN) as spawn:
        response = client.post("/startscan", json=_job(role))

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "Model role 'grader'" in detail and named in detail
    assert "secret-value" not in response.text
    spawn.assert_not_called()


@pytest.mark.parametrize(
    "role",
    [
        pytest.param("mockllm/model", id="name"),
        pytest.param(
            {
                "model": "mockllm/model",
                "base_url": "https://h/v1",
                "config": {"temperature": 0.3, "extra_headers": {"X-Trace-Id": "abc"}},
                "args": {"flavor": "plain"},
            },
            id="config",
        ),
    ],
)
def test_startscan_starts_roles_without_credentials(role: Any) -> None:
    client = TestClient(v2_api_app())

    with patch(SPAWN, side_effect=HTTPException(status_code=503)) as spawn:
        response = client.post("/startscan", json=_job(role))

    assert response.status_code == 503
    spawn.assert_called_once()
