"""Tests for the validation sets REST API endpoints."""

from __future__ import annotations

import base64
import json
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from inspect_scout import ValidationCase, validation_set
from inspect_scout._validation.writer import ValidationFileWriter
from inspect_scout._view import _api_v2_validations
from inspect_scout._view._api_v2 import v2_api_app
from pydantic import JsonValue
from starlette.status import (
    HTTP_400_BAD_REQUEST,
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
)


def _base64url(s: str) -> str:
    """Encode string as base64url (URL-safe base64 without padding)."""
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


@pytest.fixture
def client(tmp_path: Path) -> Generator[TestClient, None, None]:
    """Create a test client with the current working directory set to tmp_path."""
    import os

    original_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        yield TestClient(v2_api_app())
    finally:
        os.chdir(original_cwd)


@pytest.fixture
def validation_csv(tmp_path: Path) -> Path:
    """Create a sample CSV validation file."""
    csv_path = tmp_path / "validations" / "test.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text("id,target\nt1,true\nt2,false\n")
    return csv_path


@pytest.fixture
def validation_yaml(tmp_path: Path) -> Path:
    """Create a sample YAML validation file."""
    yaml_path = tmp_path / "validations" / "test.yaml"
    yaml_path.parent.mkdir(parents=True, exist_ok=True)
    yaml_path.write_text(
        """- id: t1
  target: true
- id: t2
  target: false
"""
    )
    return yaml_path


@pytest.fixture
def validation_yaml_nested(tmp_path: Path) -> Path:
    """Create a YAML validation file with nested split format."""
    yaml_path = tmp_path / "validations" / "nested.yaml"
    yaml_path.parent.mkdir(parents=True, exist_ok=True)
    yaml_path.write_text(
        """- split: dev
  cases:
    - id: t1
      target: true
- split: test
  cases:
    - id: t2
      target: false
"""
    )
    return yaml_path


class TestListValidations:
    """Tests for GET /validations endpoint."""

    def test_list_validations_empty(self, client: TestClient) -> None:
        """Test listing validations in empty directory."""
        response = client.get("/validations")
        assert response.status_code == 200
        paths = response.json()
        assert paths == []

    def test_list_validations_with_files(
        self, client: TestClient, validation_csv: Path, validation_yaml: Path
    ) -> None:
        """Test listing validations with CSV and YAML files."""
        response = client.get("/validations")
        assert response.status_code == 200
        paths = response.json()
        assert len(paths) == 2

        # Check that both files are listed
        assert any("test.csv" in p for p in paths)
        assert any("test.yaml" in p for p in paths)

    def test_list_validations_excludes_invalid(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        """Test that invalid files are excluded from listing."""
        # Create an invalid CSV (no id column)
        invalid_csv = tmp_path / "invalid.csv"
        invalid_csv.write_text("name,value\nfoo,1\n")

        # Create a valid CSV
        valid_csv = tmp_path / "valid.csv"
        valid_csv.write_text("id,target\nt1,true\n")

        response = client.get("/validations")
        assert response.status_code == 200
        paths = response.json()
        # Only valid file should be listed
        assert len(paths) == 1
        assert "valid.csv" in paths[0]


class TestCreateValidation:
    """Tests for POST /validations endpoint."""

    def test_create_validation_csv(self, client: TestClient, tmp_path: Path) -> None:
        """Test creating a new CSV validation file."""
        file_path = tmp_path / "new_validation.csv"
        file_uri = f"file://{file_path}"

        response = client.post(
            "/validations",
            json={
                "path": file_uri,
                "cases": [
                    {"id": "t1", "target": True},
                    {"id": "t2", "target": False},
                ],
            },
        )

        assert response.status_code == 200
        result_uri = response.json()
        assert result_uri.endswith("new_validation.csv")
        assert file_path.exists()

    def test_create_validation_yaml(self, client: TestClient, tmp_path: Path) -> None:
        """Test creating a new YAML validation file."""
        file_path = tmp_path / "new_validation.yaml"
        file_uri = f"file://{file_path}"

        response = client.post(
            "/validations",
            json={
                "path": file_uri,
                "cases": [{"id": "t1", "target": True, "split": "dev"}],
            },
        )

        assert response.status_code == 200
        result_uri = response.json()
        assert result_uri.endswith("new_validation.yaml")

    def test_create_validation_with_labels(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        """Test creating a validation file with label-based cases."""
        file_path = tmp_path / "labels.yaml"
        file_uri = f"file://{file_path}"

        response = client.post(
            "/validations",
            json={
                "path": file_uri,
                "cases": [
                    {"id": "t1", "labels": {"deception": True, "jailbreak": False}}
                ],
            },
        )

        assert response.status_code == 200
        assert file_path.exists()

    def test_create_validation_conflict(
        self, client: TestClient, validation_csv: Path
    ) -> None:
        """Test creating a file that already exists."""
        file_uri = f"file://{validation_csv}"

        response = client.post(
            "/validations",
            json={
                "path": file_uri,
                "cases": [{"id": "t1", "target": True}],
            },
        )

        assert response.status_code == HTTP_409_CONFLICT

    def test_create_validation_invalid_case(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        """Test creating with invalid case (both target and labels)."""
        file_path = tmp_path / "invalid.csv"
        file_uri = f"file://{file_path}"

        response = client.post(
            "/validations",
            json={
                "path": file_uri,
                "cases": [{"id": "t1", "target": True, "labels": {"foo": True}}],
            },
        )

        assert response.status_code == HTTP_400_BAD_REQUEST

    def test_create_validation_neither_target_nor_labels(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        """Test creating with invalid case (neither target nor labels)."""
        file_path = tmp_path / "invalid.csv"
        file_uri = f"file://{file_path}"

        response = client.post(
            "/validations",
            json={
                "path": file_uri,
                "cases": [{"id": "t1", "split": "dev"}],
            },
        )

        assert response.status_code == HTTP_400_BAD_REQUEST

    def test_create_validation_missing_id(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        """Test creating with missing case id."""
        file_path = tmp_path / "invalid.csv"
        file_uri = f"file://{file_path}"

        response = client.post(
            "/validations",
            json={
                "path": file_uri,
                "cases": [{"target": True}],
            },
        )

        assert response.status_code == HTTP_400_BAD_REQUEST

    def test_create_validation_path_traversal(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        """Test that path traversal is rejected."""
        # Try to escape project directory
        file_uri = "file:///etc/passwd"

        response = client.post(
            "/validations",
            json={
                "path": file_uri,
                "cases": [{"id": "t1", "target": True}],
            },
        )

        assert response.status_code == HTTP_400_BAD_REQUEST


class TestGetValidationCases:
    """Tests for GET /validations/{uri} endpoint."""

    def test_get_cases_csv(self, client: TestClient, validation_csv: Path) -> None:
        """Test getting cases from a CSV file."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)

        response = client.get(f"/validations/{encoded_uri}")

        assert response.status_code == 200
        cases = response.json()
        assert len(cases) == 2
        assert cases[0]["id"] == "t1"
        assert cases[0]["target"] is True
        assert cases[1]["id"] == "t2"
        assert cases[1]["target"] is False

    def test_get_cases_yaml(self, client: TestClient, validation_yaml: Path) -> None:
        """Test getting cases from a YAML file."""
        file_uri = f"file://{validation_yaml}"
        encoded_uri = _base64url(file_uri)

        response = client.get(f"/validations/{encoded_uri}")

        assert response.status_code == 200
        cases = response.json()
        assert len(cases) == 2

    def test_get_cases_yaml_nested(
        self, client: TestClient, validation_yaml_nested: Path
    ) -> None:
        """Test getting cases from a YAML file with nested splits."""
        file_uri = f"file://{validation_yaml_nested}"
        encoded_uri = _base64url(file_uri)

        response = client.get(f"/validations/{encoded_uri}")

        assert response.status_code == 200
        cases = response.json()
        assert len(cases) == 2
        # Cases should have split field from flattening
        assert cases[0]["split"] == "dev"
        assert cases[1]["split"] == "test"

    def test_get_cases_not_found(self, client: TestClient, tmp_path: Path) -> None:
        """Test getting cases from non-existent file."""
        file_uri = f"file://{tmp_path}/nonexistent.csv"
        encoded_uri = _base64url(file_uri)

        response = client.get(f"/validations/{encoded_uri}")

        assert response.status_code == HTTP_404_NOT_FOUND

    def test_get_cases_path_traversal(self, client: TestClient) -> None:
        """Test that path traversal is rejected."""
        file_uri = "file:///etc/passwd"
        encoded_uri = _base64url(file_uri)

        response = client.get(f"/validations/{encoded_uri}")

        assert response.status_code == HTTP_400_BAD_REQUEST


class TestDeleteValidation:
    """Tests for DELETE /validations/{uri} endpoint."""

    def test_delete_validation(self, client: TestClient, validation_csv: Path) -> None:
        """Test deleting a validation file."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)

        assert validation_csv.exists()

        response = client.delete(f"/validations/{encoded_uri}")

        assert response.status_code == 204
        assert not validation_csv.exists()

    def test_delete_validation_not_found(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        """Test deleting a non-existent file."""
        file_uri = f"file://{tmp_path}/nonexistent.csv"
        encoded_uri = _base64url(file_uri)

        response = client.delete(f"/validations/{encoded_uri}")

        assert response.status_code == HTTP_404_NOT_FOUND

    def test_delete_validation_path_traversal(self, client: TestClient) -> None:
        """Test that path traversal is rejected."""
        file_uri = "file:///etc/passwd"
        encoded_uri = _base64url(file_uri)

        response = client.delete(f"/validations/{encoded_uri}")

        assert response.status_code == HTTP_400_BAD_REQUEST


class TestGetValidationCase:
    """Tests for GET /validations/{uri}/{case_id} endpoint."""

    def test_get_case(self, client: TestClient, validation_csv: Path) -> None:
        """Test getting a specific case by ID."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("t1")

        response = client.get(f"/validations/{encoded_uri}/{encoded_case_id}")

        assert response.status_code == 200
        case = response.json()
        assert case["id"] == "t1"
        assert case["target"] is True

    def test_get_case_not_found(self, client: TestClient, validation_csv: Path) -> None:
        """Test getting a non-existent case."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("nonexistent")

        response = client.get(f"/validations/{encoded_uri}/{encoded_case_id}")

        assert response.status_code == HTTP_404_NOT_FOUND

    def test_get_case_list_id(self, client: TestClient, tmp_path: Path) -> None:
        """Test getting a case with a list ID."""
        # Create a YAML file with list IDs
        yaml_path = tmp_path / "list_ids.yaml"
        yaml_path.write_text(
            """- id: ["a", "b"]
  target: true
"""
        )

        file_uri = f"file://{yaml_path}"
        encoded_uri = _base64url(file_uri)
        # Encode the list ID as JSON
        encoded_case_id = _base64url(json.dumps(["a", "b"]))

        response = client.get(f"/validations/{encoded_uri}/{encoded_case_id}")

        assert response.status_code == 200
        case = response.json()
        assert case["id"] == ["a", "b"]


class TestUpsertValidationCase:
    """Tests for POST /validations/{uri}/{case_id} endpoint."""

    def test_create_case(self, client: TestClient, validation_csv: Path) -> None:
        """Test creating a new case."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("t3")

        response = client.post(
            f"/validations/{encoded_uri}/{encoded_case_id}",
            json={"target": True},
        )

        assert response.status_code == 200
        case = response.json()
        assert case["id"] == "t3"
        assert case["target"] is True

        # Verify the case was added
        get_response = client.get(f"/validations/{encoded_uri}")
        cases = get_response.json()
        assert len(cases) == 3

    def test_update_case(self, client: TestClient, validation_csv: Path) -> None:
        """Test updating an existing case."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("t1")

        response = client.post(
            f"/validations/{encoded_uri}/{encoded_case_id}",
            json={"target": False},  # Change from true to false
        )

        assert response.status_code == 200
        case = response.json()
        assert case["id"] == "t1"
        assert case["target"] is False

        # Verify the case was updated (count unchanged)
        get_response = client.get(f"/validations/{encoded_uri}")
        cases = get_response.json()
        assert len(cases) == 2
        t1_case = next(c for c in cases if c["id"] == "t1")
        assert t1_case["target"] is False

    def test_upsert_with_labels(
        self, client: TestClient, validation_yaml: Path
    ) -> None:
        """Test upserting a case with labels."""
        file_uri = f"file://{validation_yaml}"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("t3")

        response = client.post(
            f"/validations/{encoded_uri}/{encoded_case_id}",
            json={"labels": {"deception": True, "jailbreak": False}},
        )

        assert response.status_code == 200
        case = response.json()
        assert case["labels"] == {"deception": True, "jailbreak": False}

    def test_upsert_with_split_and_predicate(
        self, client: TestClient, validation_csv: Path
    ) -> None:
        """Test upserting a case with split and predicate."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("t3")

        response = client.post(
            f"/validations/{encoded_uri}/{encoded_case_id}",
            json={"target": 0.5, "split": "dev", "predicate": "gte"},
        )

        assert response.status_code == 200
        case = response.json()
        assert case["target"] == 0.5
        assert case["split"] == "dev"
        assert case["predicate"] == "gte"

    def test_upsert_invalid_both_target_and_labels(
        self, client: TestClient, validation_csv: Path
    ) -> None:
        """Test that providing both target and labels is rejected."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("t1")

        response = client.post(
            f"/validations/{encoded_uri}/{encoded_case_id}",
            json={"target": True, "labels": {"foo": True}},
        )

        assert response.status_code == HTTP_400_BAD_REQUEST

    def test_upsert_invalid_neither_target_nor_labels(
        self, client: TestClient, validation_csv: Path
    ) -> None:
        """Test that providing neither target nor labels is rejected."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("t1")

        response = client.post(
            f"/validations/{encoded_uri}/{encoded_case_id}",
            json={"split": "dev"},
        )

        assert response.status_code == HTTP_400_BAD_REQUEST

    def test_upsert_file_not_found(self, client: TestClient, tmp_path: Path) -> None:
        """Test upserting to a non-existent file."""
        file_uri = f"file://{tmp_path}/nonexistent.csv"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("t1")

        response = client.post(
            f"/validations/{encoded_uri}/{encoded_case_id}",
            json={"target": True},
        )

        assert response.status_code == HTTP_404_NOT_FOUND


class TestDeleteValidationCase:
    """Tests for DELETE /validations/{uri}/{case_id} endpoint."""

    def test_delete_case(self, client: TestClient, validation_csv: Path) -> None:
        """Test deleting a case."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("t1")

        response = client.delete(f"/validations/{encoded_uri}/{encoded_case_id}")

        assert response.status_code == 204

        # Verify the case was deleted
        get_response = client.get(f"/validations/{encoded_uri}")
        cases = get_response.json()
        assert len(cases) == 1
        assert cases[0]["id"] == "t2"

    def test_delete_case_not_found(
        self, client: TestClient, validation_csv: Path
    ) -> None:
        """Test deleting a non-existent case."""
        file_uri = f"file://{validation_csv}"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("nonexistent")

        response = client.delete(f"/validations/{encoded_uri}/{encoded_case_id}")

        assert response.status_code == HTTP_404_NOT_FOUND

    def test_delete_case_file_not_found(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        """Test deleting from a non-existent file."""
        file_uri = f"file://{tmp_path}/nonexistent.csv"
        encoded_uri = _base64url(file_uri)
        encoded_case_id = _base64url("t1")

        response = client.delete(f"/validations/{encoded_uri}/{encoded_case_id}")

        assert response.status_code == HTTP_404_NOT_FOUND


class TestValidationFileWriter:
    """Tests for ValidationFileWriter."""

    def test_write_preserves_nested_splits(self, tmp_path: Path) -> None:
        """Test that writing to a file with nested splits preserves the structure."""
        from inspect_scout._validation.writer import ValidationFileWriter

        # Create a YAML file with nested splits
        yaml_path = tmp_path / "nested.yaml"
        yaml_path.write_text(
            """- split: dev
  cases:
    - id: t1
      target: true
"""
        )

        writer = ValidationFileWriter(yaml_path)
        cases = writer.read_cases()

        # Add a new case
        cases.append({"id": "t2", "target": False, "split": "dev"})
        writer.write_cases(cases)

        # Read back and verify structure preserved
        import yaml

        with open(yaml_path) as f:
            data = yaml.safe_load(f)

        # Should still be nested
        assert isinstance(data, list)
        assert len(data) == 1
        assert data[0]["split"] == "dev"
        assert len(data[0]["cases"]) == 2

    def test_find_case_index_with_list_id(self, tmp_path: Path) -> None:
        """Test finding a case by list ID."""
        from inspect_scout._validation.writer import ValidationFileWriter

        yaml_path = tmp_path / "list_ids.yaml"
        yaml_path.write_text(
            """- id: ["a", "b"]
  target: true
- id: c
  target: false
"""
        )

        writer = ValidationFileWriter(yaml_path)
        cases = writer.read_cases()

        # Find by list ID
        index = writer.find_case_index(cases, ["a", "b"])
        assert index == 0

        # Find by string ID
        index = writer.find_case_index(cases, "c")
        assert index == 1

        # Not found
        index = writer.find_case_index(cases, "nonexistent")
        assert index is None


class TestFileScannerFunctions:
    """Tests for file scanner helper functions."""

    def test_is_venv_directory(self, tmp_path: Path) -> None:
        """Test venv directory detection."""
        from inspect_scout._util.venv import is_venv_directory

        # Create a venv-like directory
        venv_dir = tmp_path / ".venv"
        venv_dir.mkdir()
        (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin")

        assert is_venv_directory(venv_dir) is True

        # Regular directory
        regular_dir = tmp_path / "src"
        regular_dir.mkdir()
        assert is_venv_directory(regular_dir) is False

    def test_is_validation_file(self, tmp_path: Path) -> None:
        """Test validation file detection."""
        from inspect_scout._validation.file_scanner import is_validation_file

        # Valid CSV
        valid_csv = tmp_path / "valid.csv"
        valid_csv.write_text("id,target\nt1,true\n")
        assert is_validation_file(valid_csv) is True

        # Invalid CSV (no id column)
        invalid_csv = tmp_path / "invalid.csv"
        invalid_csv.write_text("name,value\nfoo,1\n")
        assert is_validation_file(invalid_csv) is False

        # Valid YAML
        valid_yaml = tmp_path / "valid.yaml"
        valid_yaml.write_text("- id: t1\n  target: true\n")
        assert is_validation_file(valid_yaml) is True

        # Non-validation file
        txt_file = tmp_path / "readme.txt"
        txt_file.write_text("hello")
        assert is_validation_file(txt_file) is False

    def test_scan_excludes_hidden_dirs(self, tmp_path: Path) -> None:
        """Test that hidden directories are excluded."""
        from inspect_scout._validation.file_scanner import scan_validation_files

        # Create validation file in hidden directory
        hidden_dir = tmp_path / ".hidden"
        hidden_dir.mkdir()
        hidden_file = hidden_dir / "valid.csv"
        hidden_file.write_text("id,target\nt1,true\n")

        # Create validation file in normal directory
        normal_file = tmp_path / "valid.csv"
        normal_file.write_text("id,target\nt1,true\n")

        files = list(scan_validation_files(tmp_path))

        assert len(files) == 1
        assert files[0] == normal_file

    def test_scan_excludes_node_modules(self, tmp_path: Path) -> None:
        """Test that node_modules is excluded."""
        from inspect_scout._validation.file_scanner import scan_validation_files

        # Create validation file in node_modules
        node_modules = tmp_path / "node_modules"
        node_modules.mkdir()
        node_file = node_modules / "valid.csv"
        node_file.write_text("id,target\nt1,true\n")

        # Create validation file in normal directory
        normal_file = tmp_path / "valid.csv"
        normal_file.write_text("id,target\nt1,true\n")

        files = list(scan_validation_files(tmp_path))

        assert len(files) == 1
        assert files[0] == normal_file

    def test_scan_includes_gitignored_validation_files(self, tmp_path: Path) -> None:
        """Validation files matching a `.gitignore` pattern must still be found.

        Users frequently ignore data formats wholesale (e.g. `*.csv`); a
        validation set they create through the UI must remain discoverable.
        """
        import subprocess

        from inspect_scout._validation.file_scanner import scan_validation_files

        _git_init(tmp_path)
        (tmp_path / ".gitignore").write_text("*.csv\n")
        subprocess.run(
            ["git", "add", ".gitignore"], cwd=tmp_path, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

        csv_path = tmp_path / "validations" / "test.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text("id,target\nt1,true\n")

        files = list(scan_validation_files(tmp_path))

        assert csv_path.resolve() in {f.resolve() for f in files}

    def test_scan_in_git_repo_still_excludes_node_modules(self, tmp_path: Path) -> None:
        """`EXCLUDED_DIRS` must still filter ignored files in node_modules.

        Regression guard: now that we include git-ignored files, ensure the
        directory-name exclusion still keeps `node_modules` etc. out.
        """
        from inspect_scout._validation.file_scanner import scan_validation_files

        _git_init(tmp_path)
        (tmp_path / ".gitignore").write_text("node_modules/\n")

        node_file = tmp_path / "node_modules" / "valid.csv"
        node_file.parent.mkdir(parents=True, exist_ok=True)
        node_file.write_text("id,target\nt1,true\n")

        normal_file = tmp_path / "valid.csv"
        normal_file.write_text("id,target\nt1,true\n")

        files = {f.resolve() for f in scan_validation_files(tmp_path)}

        assert normal_file.resolve() in files
        assert node_file.resolve() not in files


def test_upsert_case_with_metadata(client: TestClient, validation_csv: Path) -> None:
    """task_id and task_repeat are stored and returned when provided."""
    uri = validation_csv.as_uri()
    encoded_uri = _base64url(uri)
    case_id = _base64url("t_meta")

    resp = client.post(
        f"/validations/{encoded_uri}/{case_id}",
        json={
            "target": True,
            "task_id": "sample_42",
            "task_repeat": 3,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["task_id"] == "sample_42"
    assert data["task_repeat"] == 3

    # Read back
    get_resp = client.get(f"/validations/{encoded_uri}/{case_id}")
    assert get_resp.status_code == 200
    get_data = get_resp.json()
    assert get_data["task_id"] == "sample_42"
    assert get_data["task_repeat"] == 3


def test_upsert_case_without_metadata(client: TestClient, validation_csv: Path) -> None:
    """task_id and task_repeat are absent from response when not provided."""
    uri = validation_csv.as_uri()
    encoded_uri = _base64url(uri)
    case_id = _base64url("t_no_meta")

    resp = client.post(
        f"/validations/{encoded_uri}/{case_id}",
        json={"target": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "task_id" not in data
    assert "task_repeat" not in data


def test_metadata_persists_in_csv(client: TestClient, validation_csv: Path) -> None:
    """task_id and task_repeat appear as columns in the CSV file."""
    uri = validation_csv.as_uri()
    encoded_uri = _base64url(uri)
    case_id = _base64url("t_csv_meta")

    client.post(
        f"/validations/{encoded_uri}/{case_id}",
        json={"target": True, "task_id": "sample_7", "task_repeat": 2},
    )

    # Read the raw CSV and verify columns exist
    csv_content = validation_csv.read_text()
    assert "task_id" in csv_content
    assert "task_repeat" in csv_content
    assert "sample_7" in csv_content

    # Read back via API — list all cases
    all_resp = client.get(f"/validations/{encoded_uri}")
    assert all_resp.status_code == 200
    cases = all_resp.json()
    meta_case = next(c for c in cases if c["id"] == "t_csv_meta")
    assert meta_case["task_id"] == "sample_7"
    assert meta_case["task_repeat"] == 2


def _git_init(path: Path) -> None:
    """Initialize a git repo at `path` with a deterministic identity."""
    import subprocess

    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=path,
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize("extension", ["csv", "json", "yaml", "jsonl"])
@pytest.mark.parametrize(
    "case",
    [
        ValidationCase(id="alpha", target=True),
        ValidationCase(id="alpha", labels={"risk": True, "safe": False}),
        ValidationCase(id="alpha", target={"risk": True, "score": 0.5}),
        ValidationCase(id=["alpha"], target=False),
        ValidationCase(id=["alpha", "beta"], target=True),
        ValidationCase(id=["comma,id", 'quote"id', "犬", "line\nbreak"], target=True),
        ValidationCase(id=["001", "NA"], target=True, split="dev", predicate="eq"),
    ],
)
def test_create_validation_round_trip(
    client: TestClient, tmp_path: Path, extension: str, case: ValidationCase
) -> None:
    path = tmp_path / f"round_trip.{extension}"
    response = client.post(
        "/validations",
        json={"path": path.as_uri(), "cases": [case.model_dump(exclude_none=True)]},
    )
    assert response.status_code == 200
    assert validation_set(path).cases == [case]


def test_csv_writer_preserves_structured_cases(tmp_path: Path) -> None:
    path = tmp_path / "cases.csv"
    case = ValidationCase(id=["alpha", "beta"], target={"risk": True, "score": 0.5})
    writer = ValidationFileWriter.create_new(path, [case])
    rows = writer.read_cases()
    writer.write_cases(rows)
    assert validation_set(path).cases == [case]
    assert list(rows[0])[0] == "id"


def test_create_empty_csv_validation(tmp_path: Path) -> None:
    path = tmp_path / "empty.csv"
    ValidationFileWriter.create_new(path, [])
    assert path.read_text() == "id,target\n"


@pytest.mark.parametrize("case_id", [["alpha"], ["alpha", "beta"]])
def test_created_csv_group_case_lifecycle(
    client: TestClient, tmp_path: Path, case_id: list[str]
) -> None:
    path = tmp_path / "groups.csv"
    created = client.post(
        "/validations",
        json={
            "path": path.as_uri(),
            "cases": [
                {"id": case_id, "target": True},
                {"id": "gamma", "target": True},
            ],
        },
    )
    assert created.status_code == 200
    uri = _base64url(path.as_uri())
    route = f"/validations/{uri}/{_base64url(json.dumps(case_id))}"

    retrieved = client.get(route)
    assert retrieved.status_code == 200
    assert retrieved.json() == {"id": case_id, "target": True}

    for target in (False, True, False):
        updated = client.post(route, json={"target": target})
        assert updated.status_code == 200
        assert validation_set(path).cases == [
            ValidationCase(id=case_id, target=target),
            ValidationCase(id="gamma", target=True),
        ]
    assert client.get(route).json() == {"id": case_id, "target": False}
    listed = client.get(f"/validations/{uri}").json()
    assert [case["id"] for case in listed] == [case_id, "gamma"]

    assert client.delete(route).status_code == 204
    assert client.get(route).status_code == 404
    assert validation_set(path).cases == [ValidationCase(id="gamma", target=True)]


def test_csv_mixed_target_update_preserves_other_cases(
    client: TestClient, tmp_path: Path
) -> None:
    path = tmp_path / "targets.csv"
    created = client.post(
        "/validations",
        json={
            "path": path.as_uri(),
            "cases": [{"id": "alpha", "target": True}, {"id": "beta", "target": False}],
        },
    )
    assert created.status_code == 200
    before = path.read_bytes()
    route = f"/validations/{_base64url(path.as_uri())}/{_base64url('beta')}"
    updated = client.post(route, json={"target": {"risk": False}})
    assert updated.status_code == 400
    assert "mix scalar and dictionary targets" in updated.json()["detail"]
    assert path.read_bytes() == before
    assert validation_set(path).cases == [
        ValidationCase(id="alpha", target=True),
        ValidationCase(id="beta", target=False),
    ]


@pytest.mark.parametrize(
    ("cases", "update"),
    [
        ([{"id": "alpha", "target": True}], {"labels": {"risk": True}}),
        ([{"id": "alpha", "labels": {"risk": True}}], {"target": True}),
    ],
)
def test_csv_target_and_label_update_preserves_file(
    client: TestClient,
    tmp_path: Path,
    cases: list[dict[str, object]],
    update: dict[str, object],
) -> None:
    path = tmp_path / "schema.csv"
    created = client.post("/validations", json={"path": path.as_uri(), "cases": cases})
    assert created.status_code == 200
    before = path.read_bytes()
    route = f"/validations/{_base64url(path.as_uri())}/{_base64url('beta')}"
    response = client.post(route, json=update)
    assert response.status_code == 400
    assert "cannot mix target and label cases" in response.json()["detail"]
    assert path.read_bytes() == before


def test_csv_mixed_target_creation_does_not_write_file(
    client: TestClient, tmp_path: Path
) -> None:
    path = tmp_path / "mixed.csv"
    response = client.post(
        "/validations",
        json={
            "path": path.as_uri(),
            "cases": [
                {"id": "alpha", "target": True},
                {"id": "beta", "target": {"risk": False}},
            ],
        },
    )
    assert response.status_code == 400
    assert "mix scalar and dictionary targets" in response.json()["detail"]
    assert not path.exists()


@pytest.mark.parametrize("target", [True, {"risk": True}])
def test_csv_target_and_label_creation_does_not_write_file(
    client: TestClient, tmp_path: Path, target: bool | dict[str, bool]
) -> None:
    path = tmp_path / "mixed_labels.csv"
    response = client.post(
        "/validations",
        json={
            "path": path.as_uri(),
            "cases": [
                {"id": "alpha", "target": target},
                {"id": "beta", "labels": {"risk": False}},
            ],
        },
    )
    assert response.status_code == 400
    assert "mix target and label cases" in response.json()["detail"]
    assert not path.exists()


@pytest.mark.parametrize("field", ["target", "labels"])
@pytest.mark.parametrize("update", [False, True])
def test_csv_empty_dictionary_rejected_before_write(
    client: TestClient, tmp_path: Path, field: str, update: bool
) -> None:
    path = tmp_path / "empty_dictionary.csv"
    before: bytes | None = None
    if update:
        created = client.post(
            "/validations",
            json={"path": path.as_uri(), "cases": [{"id": "alpha", "target": True}]},
        )
        assert created.status_code == 200
        before = path.read_bytes()
        route = f"/validations/{_base64url(path.as_uri())}/{_base64url('alpha')}"
        response = client.post(route, json={field: {}})
    else:
        response = client.post(
            "/validations",
            json={"path": path.as_uri(), "cases": [{"id": "alpha", field: {}}]},
        )
    assert response.status_code == 400
    assert "empty dictionaries" in response.json()["detail"]
    if before is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == before


@pytest.mark.parametrize("field", ["target", "labels"])
@pytest.mark.parametrize("update", [False, True])
def test_csv_sparse_schema_rejected_before_write(
    client: TestClient, tmp_path: Path, field: str, update: bool
) -> None:
    path = tmp_path / "sparse.csv"
    before: bytes | None = None
    if update:
        response = client.post(
            "/validations",
            json={
                "path": path.as_uri(),
                "cases": [
                    {"id": "alpha", field: {"risk": True}},
                    {"id": "beta", field: {"risk": False}},
                ],
            },
        )
        assert response.status_code == 200
        before = path.read_bytes()
        route = f"/validations/{_base64url(path.as_uri())}/{_base64url('beta')}"
        response = client.post(route, json={field: {"other": False}})
    else:
        response = client.post(
            "/validations",
            json={
                "path": path.as_uri(),
                "cases": [
                    {"id": "alpha", field: {"risk": True}},
                    {"id": "beta", field: {"other": False}},
                ],
            },
        )
    assert response.status_code == 400
    assert "matching dictionary target or label keys" in response.json()["detail"]
    if before is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == before


@pytest.mark.parametrize("prefix", ["target", "label"])
def test_handwritten_sparse_csv_keeps_working(
    client: TestClient, tmp_path: Path, prefix: str
) -> None:
    path = tmp_path / "sparse.csv"
    path.write_text(
        f"id,{prefix}_risk,{prefix}_safe\nalpha,true,\nbeta,,false\ngamma,,true\n"
    )
    uri = _base64url(path.as_uri())
    assert client.delete(f"/validations/{uri}/{_base64url('gamma')}").status_code == 204
    field = "target" if prefix == "target" else "labels"
    updated = client.post(
        f"/validations/{uri}/{_base64url('beta')}",
        json={field: {"risk": True, "safe": False}},
    )
    assert updated.status_code == 200
    assert path.read_text() == (
        f"id,{prefix}_risk,{prefix}_safe\nalpha,True,\nbeta,True,False\n"
    )

    before = path.read_bytes()
    sparse = client.post(
        f"/validations/{uri}/{_base64url('delta')}", json={field: {"risk": True}}
    )
    assert sparse.status_code == 400
    assert "matching dictionary target or label keys" in sparse.json()["detail"]
    assert path.read_bytes() == before


def test_handwritten_blank_csv_target_keeps_working(
    client: TestClient, tmp_path: Path
) -> None:
    path = tmp_path / "blank.csv"
    path.write_text("id,target\nalpha,\nbeta,yes\ngamma,no\n")
    uri = _base64url(path.as_uri())
    updated = client.post(
        f"/validations/{uri}/{_base64url('beta')}", json={"target": "no"}
    )
    assert updated.status_code == 200
    assert client.delete(f"/validations/{uri}/{_base64url('gamma')}").status_code == 204
    assert path.read_text() == "id,target\nalpha,\nbeta,no\n"


# The case route already decodes a JSON array as a group ID, so a JSON-like
# scalar ID can only arrive through creation.
@pytest.mark.parametrize(
    ("case_id", "update"), [("a,b", False), ("a,b", True), ('["a"]', False)]
)
def test_csv_scalar_id_read_as_group_rejected_before_write(
    client: TestClient, tmp_path: Path, case_id: str, update: bool
) -> None:
    path = tmp_path / "ids.csv"
    before: bytes | None = None
    if update:
        created = client.post(
            "/validations",
            json={"path": path.as_uri(), "cases": [{"id": "alpha", "target": True}]},
        )
        assert created.status_code == 200
        before = path.read_bytes()
        route = f"/validations/{_base64url(path.as_uri())}/{_base64url(case_id)}"
        response = client.post(route, json={"target": False})
    else:
        response = client.post(
            "/validations",
            json={"path": path.as_uri(), "cases": [{"id": case_id, "target": True}]},
        )
    assert response.status_code == 400
    assert "as a group ID" in response.json()["detail"]
    if before is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    "target",
    [
        {"risk": None, "safe": True},
        {"risk": "", "safe": True},
        {"risk": "NA", "safe": True},
        {"risk": "null", "safe": True},
        {"": True},
        "",
    ],
)
@pytest.mark.parametrize("update", [False, True])
def test_csv_empty_target_value_rejected_before_write(
    client: TestClient, tmp_path: Path, target: object, update: bool
) -> None:
    path = tmp_path / "values.csv"
    before: bytes | None = None
    if update:
        created = client.post(
            "/validations",
            json={
                "path": path.as_uri(),
                "cases": [{"id": "alpha", "target": {"risk": True, "safe": True}}],
            },
        )
        assert created.status_code == 200
        before = path.read_bytes()
        route = f"/validations/{_base64url(path.as_uri())}/{_base64url('alpha')}"
        response = client.post(route, json={"target": target})
    else:
        response = client.post(
            "/validations",
            json={"path": path.as_uri(), "cases": [{"id": "alpha", "target": target}]},
        )
    assert response.status_code == 400
    assert "non-empty keys and values" in response.json()["detail"]
    if before is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == before


def test_csv_handwritten_comma_id_found_by_scalar_route(
    client: TestClient, tmp_path: Path
) -> None:
    path = tmp_path / "handwritten.csv"
    path.write_text('id,target\n"a,b",true\ngamma,false\n')
    before = path.read_bytes()
    route = f"/validations/{_base64url(path.as_uri())}/{_base64url('a,b')}"

    retrieved = client.get(route)
    assert retrieved.status_code == 200
    assert retrieved.json() == {"id": ["a", "b"], "target": True}

    updated = client.post(route, json={"target": False})
    assert updated.status_code == 400
    assert "as a group ID" in updated.json()["detail"]
    assert path.read_bytes() == before

    assert client.delete(route).status_code == 204
    assert validation_set(path).cases == [ValidationCase(id="gamma", target=False)]


@pytest.mark.parametrize("target", [[1, 2], {"risk": [1, 2]}, {"risk": {"level": 1}}])
def test_csv_nested_target_rejected_before_write(
    client: TestClient, tmp_path: Path, target: object
) -> None:
    path = tmp_path / "nested.csv"
    response = client.post(
        "/validations",
        json={"path": path.as_uri(), "cases": [{"id": "alpha", "target": target}]},
    )
    assert response.status_code == 400
    assert "nested target or label values" in response.json()["detail"]
    assert not path.exists()


@pytest.mark.parametrize(
    ("original", "update", "expected"),
    [
        ("id,target_x\nalpha,1\n", {"target": True}, "id,target\nalpha,True\n"),
        (
            "id,target_x\nalpha,1\n",
            {"labels": {"risk": True}},
            "id,label_risk\nalpha,True\n",
        ),
        ("id,target\nalpha,1\n", {"target": {"x": 2}}, "id,target_x\nalpha,2\n"),
    ],
)
def test_csv_single_case_can_change_schema(
    client: TestClient,
    tmp_path: Path,
    original: str,
    update: dict[str, object],
    expected: str,
) -> None:
    path = tmp_path / "single.csv"
    path.write_text(original)
    route = f"/validations/{_base64url(path.as_uri())}/{_base64url('alpha')}"
    assert client.post(route, json=update).status_code == 200
    assert path.read_text() == expected


def test_csv_empty_group_id_rejected_before_write(
    client: TestClient, tmp_path: Path
) -> None:
    path = tmp_path / "empty_group.csv"
    response = client.post(
        "/validations",
        json={"path": path.as_uri(), "cases": [{"id": [], "target": True}]},
    )
    assert response.status_code == 400
    assert "group IDs must not be empty" in response.json()["detail"]
    assert not path.exists()


@pytest.mark.parametrize("target", [" ", "\t", {"risk": " "}])
def test_csv_whitespace_target_round_trips(
    client: TestClient, tmp_path: Path, target: object
) -> None:
    path = tmp_path / "whitespace.csv"
    response = client.post(
        "/validations",
        json={"path": path.as_uri(), "cases": [{"id": "alpha", "target": target}]},
    )
    assert response.status_code == 200
    cases = validation_set(path).cases
    assert [case.model_dump(exclude_none=True) for case in cases] == [
        {"id": "alpha", "target": target}
    ]


def test_csv_case_with_numeric_task_id_can_be_updated(
    client: TestClient, tmp_path: Path
) -> None:
    path = tmp_path / "cases.csv"
    path.write_text("id,target,task_id\nabc,true,1\n")
    route = f"/validations/{_base64url(path.as_uri())}/{_base64url('abc')}"

    case = client.get(route).json()
    assert case["task_id"] == "1"

    updated = client.post(route, json={"target": False, "task_id": case["task_id"]})
    assert updated.status_code == 200
    assert client.get(route).json() == {"id": "abc", "target": False, "task_id": "1"}


@pytest.fixture
def no_trash(monkeypatch: pytest.MonkeyPatch) -> None:
    """Delete files outright instead of filling the user's trash."""
    monkeypatch.setattr(_api_v2_validations, "send2trash", lambda p: Path(p).unlink())


NON_VALIDATION_FILES = {
    "header_only.csv": "name,value\n",
    "zero_bytes.csv": "",
    "records.json": '[{"name": "foo"}]',
    "records_with_ids.json": '[{"id": "t1", "name": "foo"}]',
    "scalars.json": "[1, 2]",
    "settings.json": '{"name": "foo"}',
    "records.yaml": "- name: foo\n",
    "settings.yml": "name: foo\n",
    "records.jsonl": '{"name": "foo"}\n',
    "split_counts.json": '[{"split": "dev", "cases": 42}]',
    "partly_split.yaml": """
- {split: dev, cases: [{id: t1, target: true}]}
- {split: test, cases: 42}
""",
    "stray_scalar.json": '[{"id": "t1", "target": true}, 3]',
    "stray_scalar.jsonl": '{"id": "t1", "target": true}\n3\n',
    "stray_split_scalar.json": '[{"split": "dev", "cases": [{"id": "t1", "target": 1}, 3]}]',
    "broken.json": "[",
    "notes.txt": "id,target\nt1,true\n",
}


@pytest.mark.usefixtures("no_trash")
@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("GET", "", None),
        ("GET", f"/{_base64url('t1')}", None),
        ("POST", f"/{_base64url('t1')}", {"target": True}),
        ("DELETE", f"/{_base64url('t1')}", None),
        ("DELETE", "", None),
        ("PUT", "/rename", {"name": "renamed"}),
    ],
    ids=["read", "read-case", "upsert-case", "delete-case", "delete", "rename"],
)
def test_routes_refuse_file_that_is_not_a_validation_set(
    client: TestClient,
    tmp_path: Path,
    method: str,
    suffix: str,
    body: dict[str, JsonValue] | None,
) -> None:
    file_path = tmp_path / "data.csv"
    file_path.write_text("name,value\nfoo,3\n")

    response = client.request(
        method, f"/validations/{_base64url(file_path.as_uri())}{suffix}", json=body
    )

    assert response.status_code == HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "File is not a validation set"
    assert [p.name for p in tmp_path.iterdir()] == ["data.csv"]
    assert file_path.read_text() == "name,value\nfoo,3\n"


@pytest.mark.usefixtures("no_trash")
@pytest.mark.parametrize("name", NON_VALIDATION_FILES)
def test_delete_refuses_files_that_are_not_validation_sets(
    client: TestClient, tmp_path: Path, name: str
) -> None:
    file_path = tmp_path / name
    file_path.write_text(NON_VALIDATION_FILES[name])

    response = client.delete(f"/validations/{_base64url(file_path.as_uri())}")

    assert response.status_code == HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "File is not a validation set"
    assert file_path.read_text() == NON_VALIDATION_FILES[name]


@pytest.mark.usefixtures("no_trash")
@pytest.mark.parametrize("extension", [".csv", ".yaml", ".yml", ".json", ".jsonl"])
@pytest.mark.parametrize("stem", ["set", "my set", "50%", "a%20b"])
def test_empty_validation_set_lifecycle(
    client: TestClient, tmp_path: Path, stem: str, extension: str
) -> None:
    """An empty set, whether new or emptied, can be edited, renamed and deleted."""
    path = (tmp_path / f"{stem}{extension}").as_uri()
    response = client.post("/validations", json={"path": path, "cases": []})
    assert response.status_code == 200
    url = f"/validations/{_base64url(response.json())}"
    case_url = f"{url}/{_base64url('t1')}"

    for _ in range(2):
        assert client.get(url).json() == []
        assert client.get(case_url).status_code == HTTP_404_NOT_FOUND
        assert client.post(case_url, json={"target": True}).status_code == 200
        assert client.get(url).json() == [{"id": "t1", "target": True}]
        assert client.delete(case_url).status_code == 204

    response = client.put(f"{url}/rename", json={"name": f"{stem} 2"})
    assert response.status_code == 200
    assert [p.name for p in tmp_path.iterdir()] == [f"{stem} 2{extension}"]

    response = client.delete(f"/validations/{_base64url(response.json())}")
    assert response.status_code == 204
    assert list(tmp_path.iterdir()) == []


def test_emptied_nested_split_set_accepts_cases(
    client: TestClient, tmp_path: Path
) -> None:
    file_path = tmp_path / "nested.yaml"
    file_path.write_text("- split: dev\n  cases:\n  - {id: t1, target: true}\n")
    case_url = f"/validations/{_base64url(file_path.as_uri())}/{_base64url('t1')}"

    assert client.delete(case_url).status_code == 204
    assert client.post(case_url, json={"target": True}).status_code == 200


@pytest.mark.parametrize("cases", ["[]", ""])
def test_empty_split_group_accepts_cases(
    client: TestClient, tmp_path: Path, cases: str
) -> None:
    file_path = tmp_path / "nested.yaml"
    file_path.write_text(f"- split: dev\n  cases: {cases}\n")
    url = f"/validations/{_base64url(file_path.as_uri())}"

    assert client.get(url).json() == []
    response = client.post(
        f"{url}/{_base64url('t1')}", json={"target": True, "split": "dev"}
    )

    assert response.status_code == 200
    assert client.get(url).json() == [{"id": "t1", "target": True, "split": "dev"}]


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("set.json", '[{"id": "t1"}, {"id": "t2", "target": true}]'),
        ("set.yaml", "- {id: t1}\n- {id: t2, target: true}\n"),
        ("set.jsonl", '{"id": "t1"}\n{"id": "t2", "target": true}\n'),
    ],
)
def test_set_is_recognized_when_first_case_has_no_target(
    client: TestClient, tmp_path: Path, name: str, content: str
) -> None:
    file_path = tmp_path / name
    file_path.write_text(content)

    response = client.get(f"/validations/{_base64url(file_path.as_uri())}")

    assert response.status_code == 200
    assert [case["id"] for case in response.json()] == ["t1", "t2"]


@pytest.mark.usefixtures("no_trash")
@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("set.json", '[{"id": "t1", "target": true}, {"id": "t2", "split": "dev"}]'),
        ("set.yaml", "- {id: t1, target: true}\n- {id: t2, split: dev}\n"),
        ("set.jsonl", '{"id": "t1", "target": true}\n{"id": "t2", "split": "dev"}\n'),
    ],
)
def test_set_stays_editable_when_only_unlabeled_cases_remain(
    client: TestClient, tmp_path: Path, name: str, content: str
) -> None:
    file_path = tmp_path / name
    file_path.write_text(content)
    url = f"/validations/{_base64url(file_path.as_uri())}"

    assert client.delete(f"{url}/{_base64url('t1')}").status_code == 204

    assert client.get(url).json() == [{"id": "t2", "split": "dev"}]
    case_url = f"{url}/{_base64url('t2')}"
    assert client.post(case_url, json={"target": True}).status_code == 200
    assert client.delete(url).status_code == 204


def test_symlink_is_checked_in_the_format_of_its_target(
    client: TestClient, tmp_path: Path
) -> None:
    content = '[{"id": "t1", "target": true}]'
    target = tmp_path / "data.csv"
    target.write_text(content)
    link = tmp_path / "data.json"
    link.symlink_to(target)

    response = client.post(
        f"/validations/{_base64url(link.as_uri())}/{_base64url('t2')}",
        json={"target": True},
    )

    assert response.status_code == HTTP_400_BAD_REQUEST
    assert target.read_text() == content


def test_malformed_record_error_names_the_file(tmp_path: Path) -> None:
    file_path = tmp_path / "set.json"
    file_path.write_text("[3]")

    with pytest.raises(ValueError, match="set.json"):
        ValidationFileWriter(file_path).read_cases()


def test_empty_labels_are_rejected(client: TestClient, tmp_path: Path) -> None:
    """Such a case would be saved without labels, leaving an unrecognized file."""
    file_path = tmp_path / "set.json"
    file_path.write_text("[]")

    upsert = client.post(
        f"/validations/{_base64url(file_path.as_uri())}/{_base64url('t1')}",
        json={"labels": {}},
    )
    create = client.post(
        "/validations",
        json={
            "path": (tmp_path / "new.json").as_uri(),
            "cases": [{"id": "t1", "labels": {}}],
        },
    )

    assert upsert.status_code == HTTP_400_BAD_REQUEST
    assert file_path.read_text() == "[]"
    assert create.status_code == HTTP_400_BAD_REQUEST
    assert not (tmp_path / "new.json").exists()
