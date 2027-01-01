"""Read and write validation files preserving format."""

import io
import json
import math
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import yaml

from .types import ValidationCase
from .validation import (
    _convert_csv_types,
    _flatten_labels_in_data,
    _flatten_splits_in_data,
    _parse_id,
    _read_csv,
)

FileFormat = Literal["csv", "yaml", "json", "jsonl"]


def _has_nested_split_format(data: list[Any]) -> bool:
    """Check if data uses nested split format ({split: name, cases: [...]})."""
    if not data or not isinstance(data[0], dict):
        return False
    first_item = data[0]
    return "split" in first_item and "cases" in first_item and "id" not in first_item


def _check_records(data: list[Any], file_path: Path) -> None:
    """Check that every case is an object and every split group holds a list.

    Raises:
        ValueError: If the data has anything else, which a rewrite would lose.
    """
    for item in data:
        if _has_nested_split_format([item]):
            cases = item["cases"]
            # A split with nothing after "cases:" in YAML is empty.
            records = [] if cases is None else cases
        else:
            records = [item]
        if not isinstance(records, list) or not all(
            isinstance(record, dict) for record in records
        ):
            raise ValueError(f"Expected validation cases to be objects in {file_path}")


def _has_valid_columns(columns: list[str]) -> bool:
    """Check if columns contain required validation file structure."""
    if "id" not in columns:
        return False
    has_target = "target" in columns
    has_target_cols = any(c.startswith("target_") for c in columns)
    has_label_cols = any(c.startswith("label_") for c in columns)
    return has_target or has_target_cols or has_label_cols


def _has_valid_case(cases: list[dict[str, Any]]) -> bool:
    """Check if any case has the required fields, as other cases may omit them."""
    return any(_has_valid_columns(list(case)) for case in cases)


def _load_raw_data(
    file_path: Path,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Load raw data from a validation file.

    Returns:
        Tuple of (flattened cases, has_nested_splits, is_valid).
        is_valid is True if the file has valid validation columns,
        or if the file is empty (for JSON/YAML/JSONL formats).
    """
    suffix = file_path.suffix.lower()

    if suffix == ".csv":
        df = _read_csv(file_path)
        df = _convert_csv_types(df)
        columns = list(df.columns)
        # Convert DataFrame to list of dicts, handling NaN
        cases: list[dict[str, Any]] = []
        for _, row in df.iterrows():
            case: dict[str, Any] = {}
            for col in df.columns:
                val = row[col]
                if pd.isna(val):
                    continue
                case[col] = (
                    _parse_id(val) if col == "id" and isinstance(val, str) else val
                )
            cases.append(case)
        is_valid = _has_valid_columns(columns)
        return cases, False, is_valid

    elif suffix in {".yaml", ".yml"}:
        with open(file_path, "r") as f:
            data = yaml.safe_load(f)
        if not isinstance(data, list):
            raise ValueError(f"Expected list in {file_path}")
        _check_records(data, file_path)
        has_nested = _has_nested_split_format(data)
        data = _flatten_splits_in_data(data)
        data = _flatten_labels_in_data(data)
        if not data:
            return data, has_nested, False
        return data, has_nested, _has_valid_case(data)

    elif suffix == ".json":
        with open(file_path, "r") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError(f"Expected list in {file_path}")
        _check_records(data, file_path)
        has_nested = _has_nested_split_format(data)
        data = _flatten_splits_in_data(data)
        data = _flatten_labels_in_data(data)
        if not data:
            return data, has_nested, False
        return data, has_nested, _has_valid_case(data)

    elif suffix == ".jsonl":
        with open(file_path, "r") as f:
            data = [json.loads(line) for line in f if line.strip()]
        _check_records(data, file_path)
        data = _flatten_labels_in_data(data)
        if not data:
            return data, False, False
        return data, False, _has_valid_case(data)

    else:
        raise ValueError(f"Unsupported file format: {suffix}")


def _unflatten_columns(
    cases: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Convert prefixed flat keys back to nested dicts.

    For each prefix in prefix_to_key, keys like "label_foo" become
    {"labels": {"foo": value}} (using the mapped nested key name).
    """
    prefix_to_key = {
        "label_": "labels",
        "target_": "target",
    }
    unflattened = []
    for case in cases:
        if not isinstance(case, dict):
            unflattened.append(case)
            continue

        new_case = dict(case)
        for prefix, nested_key in prefix_to_key.items():
            matched = {k: v for k, v in new_case.items() if k.startswith(prefix)}
            if matched:
                for k in matched:
                    del new_case[k]
                new_case[nested_key] = {k[len(prefix) :]: v for k, v in matched.items()}
        unflattened.append(new_case)
    return unflattened


def _nest_by_splits(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group cases by split into nested format."""
    splits: dict[str | None, list[dict[str, Any]]] = {}

    for case in cases:
        split = case.get("split")
        case_without_split = {k: v for k, v in case.items() if k != "split"}
        if split not in splits:
            splits[split] = []
        splits[split].append(case_without_split)

    result: list[dict[str, Any]] = []
    for split_name, split_cases in splits.items():
        if split_name is not None:
            result.append({"split": split_name, "cases": split_cases})
        else:
            result.extend(split_cases)

    return result


def _csv_row(case: dict[str, Any]) -> dict[str, Any]:
    row = dict(case)
    if isinstance(row.get("id"), list):
        row["id"] = json.dumps(row["id"], ensure_ascii=False)
    if isinstance(row.get("target"), dict):
        target = row.pop("target")
        row.update({f"target_{key}": value for key, value in target.items()})
    return row


def _read_back_as_missing(value: str) -> bool:
    """Whether pandas reads this cell back as a missing value (e.g. "NA")."""
    buffer = io.StringIO()
    # The second column keeps a whitespace-only value off a blank line.
    pd.DataFrame({"value": [value], "row": [0]}).to_csv(buffer, index=False)
    buffer.seek(0)
    return bool(pd.read_csv(buffer, dtype=str)["value"].isna().iloc[0])


def _check_new_csv_row(case: dict[str, Any], row: dict[str, Any]) -> None:
    """Reject a created or updated case that would not survive a CSV reload."""
    case_id = case.get("id")
    if case_id == []:
        raise ValueError("CSV validation group IDs must not be empty.")
    if isinstance(case_id, str) and isinstance(_parse_id(case_id), list):
        # The reader parses these as group IDs, so the case could not be
        # found again by its scalar ID.
        raise ValueError(
            f"CSV validation reads ID {case_id!r} as a group ID. "
            "Pass the ID as a list, or use JSON, YAML, or JSONL."
        )
    for key, value in row.items():
        if (key == "target" or key.startswith(("target_", "label_"))) and (
            value is None
            or (isinstance(value, float) and math.isnan(value))
            or key in ("target_", "label_")
            or (isinstance(value, str) and _read_back_as_missing(value))
        ):
            # Empty cells are read back as missing values.
            raise ValueError(
                "CSV validation targets and labels require non-empty keys and "
                "values. Use JSON, YAML, or JSONL for these cases."
            )
        if (key == "target" or key.startswith(("target_", "label_"))) and isinstance(
            value, (list, dict)
        ):
            raise ValueError(
                "CSV validation cannot store nested target or label values. "
                "Use JSON, YAML, or JSONL for these cases."
            )
    if not _has_valid_columns(list(row)):
        raise ValueError(
            "CSV validation cases require a target or non-empty target/label "
            "columns. Use JSON, YAML, or JSONL for empty dictionaries."
        )


def _csv_kinds(row: dict[str, Any]) -> set[str]:
    kinds = set()
    if "target" in row:
        kinds.add("scalar")
    if any(key.startswith("target_") for key in row):
        kinds.add("dict")
    if any(key.startswith("label_") for key in row):
        kinds.add("label")
    return kinds


def _check_csv_schema(
    rows: list[dict[str, Any]], changed: set[int], columns: list[str]
) -> None:
    """Check that changed rows fit the schema of the other rows.

    Rows that are not changed are written back as they were read, so files
    edited by hand keep working as before.
    """
    all_kinds = set().union(*(_csv_kinds(row) for row in rows))
    for index in changed:
        kinds = _csv_kinds(rows[index])
        if ("label" in kinds and all_kinds & {"scalar", "dict"}) or (
            kinds & {"scalar", "dict"} and "label" in all_kinds
        ):
            raise ValueError(
                "CSV validation cannot mix target and label cases. "
                "Use a separate validation file for each schema."
            )
        if ("scalar" in kinds and "dict" in all_kinds) or (
            "dict" in kinds and "scalar" in all_kinds
        ):
            raise ValueError(
                "CSV validation cannot mix scalar and dictionary targets. "
                "Use JSON, YAML, or JSONL for mixed target types."
            )

    # The reader applies every prefixed column to every case, so a changed
    # row must have exactly the keys of the existing file or other rows.
    unchanged = [row for index, row in enumerate(rows) if index not in changed]
    for prefix in ("target_", "label_"):
        expected = {key for key in columns if key.startswith(prefix)} | {
            key for row in unchanged for key in row if key.startswith(prefix)
        }
        if not expected:
            expected = {
                key
                for index in changed
                for key in rows[index]
                if key.startswith(prefix)
            }
        for index in changed:
            keys = {key for key in rows[index] if key.startswith(prefix)}
            if keys != expected:
                raise ValueError(
                    "CSV validation requires matching dictionary target or label "
                    "keys across cases. Use a separate file for each schema."
                )


def _write_csv_file(
    file_path: Path,
    cases: list[dict[str, Any]],
    changed: set[int] | None = None,
    columns: list[str] | None = None,
) -> None:
    """Write cases to a CSV file.

    Args:
        file_path: The CSV file to write.
        cases: All cases in the file.
        changed: Indices of the cases being created or updated. These are
            checked before anything is written. None means all cases.
        columns: Columns of the existing file, kept in their original order.
    """
    columns = list(columns or [])
    if not cases:
        df = pd.DataFrame(columns=["id", "target"])
    else:
        if changed is None:
            changed = set(range(len(cases)))
        flattened = _flatten_labels_in_data(cases)
        rows = [_csv_row(case) for case in flattened]
        for index in changed:
            _check_new_csv_row(flattened[index], rows[index])
        if len(changed) == len(rows):
            # No existing row is kept, so the file's old columns do not apply.
            columns = []
        _check_csv_schema(rows, changed, columns)
        row_keys = [key for row in rows for key in row]
        df = pd.DataFrame(
            rows,
            columns=list(dict.fromkeys([*columns, *row_keys])) or None,
        )

    # Ensure id is the first column
    cols = list(df.columns)
    if "id" in cols:
        cols.remove("id")
        cols = ["id"] + cols
        df = df[cols]

    df.to_csv(file_path, index=False)


class ValidationFileWriter:
    """Read and write validation files preserving their format.

    Supports CSV, YAML, JSON, and JSONL formats. For YAML/JSON files, detects
    and preserves the nested split format when present.
    """

    def __init__(self, file_path: Path) -> None:
        """Initialize the writer for an existing file.

        Args:
            file_path: Path to the validation file.

        Raises:
            FileNotFoundError: If the file does not exist.
        """
        self.file_path = file_path.resolve()
        if not self.file_path.exists():
            raise FileNotFoundError(f"Validation file not found: {file_path}")

        self._format = self._detect_format()
        self._has_nested_splits = False
        self._csv_columns: list[str] = []

    def _detect_format(self) -> FileFormat:
        """Detect the file format from the extension."""
        suffix = self.file_path.suffix.lower()
        if suffix == ".csv":
            return "csv"
        elif suffix in {".yaml", ".yml"}:
            return "yaml"
        elif suffix == ".json":
            return "json"
        elif suffix == ".jsonl":
            return "jsonl"
        else:
            raise ValueError(f"Unsupported file format: {suffix}")

    @property
    def format(self) -> FileFormat:
        """Return the file format."""
        return self._format

    def read_cases(self) -> list[dict[str, Any]]:
        """Read all cases from the validation file.

        Returns:
            List of case dictionaries with flattened structure.
        """
        cases, self._has_nested_splits, _ = _load_raw_data(self.file_path)
        if self._format == "csv":
            self._csv_columns = [
                str(column) for column in pd.read_csv(self.file_path, nrows=0).columns
            ]
        return cases

    def write_cases(
        self,
        cases: list[dict[str, Any]],
        nested_splits: bool | None = None,
        changed: set[int] | None = None,
    ) -> None:
        """Write cases to the validation file.

        Args:
            cases: List of case dictionaries to write.
            nested_splits: Whether to use nested split format for YAML/JSON.
                          If None, preserves the original format detected on read.
            changed: Indices of created or updated cases, which CSV files check
                before writing. None means all cases.
        """
        use_nested = (
            nested_splits if nested_splits is not None else self._has_nested_splits
        )

        if self._format == "csv":
            _write_csv_file(self.file_path, cases, changed, self._csv_columns)
        elif self._format == "yaml":
            self._write_structured(cases, use_nested, "yaml")
        elif self._format == "json":
            self._write_structured(cases, use_nested, "json")
        elif self._format == "jsonl":
            self._write_jsonl(cases)

    def _write_structured(
        self,
        cases: list[dict[str, Any]],
        nested_splits: bool,
        fmt: Literal["yaml", "json"],
    ) -> None:
        """Write cases to YAML or JSON format."""
        data = _unflatten_columns(cases)
        if nested_splits:
            data = _nest_by_splits(data)

        with open(self.file_path, "w") as f:
            if fmt == "yaml":
                yaml.safe_dump(data, f, default_flow_style=False, sort_keys=False)
            else:
                json.dump(data, f, indent=2)

    def _write_jsonl(self, cases: list[dict[str, Any]]) -> None:
        """Write cases to JSONL format."""
        data = _unflatten_columns(cases)
        with open(self.file_path, "w") as f:
            for case in data:
                f.write(json.dumps(case) + "\n")

    def find_case_index(
        self, cases: list[dict[str, Any]], case_id: str | list[str]
    ) -> int | None:
        """Find the index of a case by its ID.

        Args:
            cases: List of case dictionaries.
            case_id: The ID to search for (string or list of strings).

        Returns:
            Index of the matching case, or None if not found.
        """
        if isinstance(case_id, str) and self.format == "csv":
            # Match the reader, which parses comma-separated CSV IDs as groups.
            case_id = _parse_id(case_id)
        search_id = case_id if isinstance(case_id, list) else [case_id]
        search_id_set = set(search_id) if len(search_id) > 1 else None
        search_id_single = search_id[0] if len(search_id) == 1 else None

        for i, case in enumerate(cases):
            case_id_value = case.get("id")
            if case_id_value is None:
                continue

            if isinstance(case_id_value, list):
                if search_id_set is not None:
                    if set(case_id_value) == search_id_set:
                        return i
                elif len(case_id_value) == 1 and case_id_value[0] == search_id_single:
                    return i
            else:
                if search_id_single is not None:
                    if str(case_id_value) == search_id_single:
                        return i
                elif len(search_id) == 1 and str(case_id_value) == search_id[0]:
                    return i

        return None

    def upsert_case(self, case: ValidationCase) -> None:
        """Create or update a case in the validation file."""
        cases = self.read_cases()
        # Flatten the labels before writing
        case_dict = _flatten_labels_in_data([case.model_dump(exclude_none=True)])[0]
        index = self.find_case_index(cases, case.id)

        if index is not None:
            cases[index] = case_dict
        else:
            index = len(cases)
            cases.append(case_dict)

        self.write_cases(cases, changed={index})

    def delete_case(self, case_id: str | list[str]) -> bool:
        """Delete a case from the validation file.

        Returns:
            True if a case was deleted, False if not found.
        """
        cases = self.read_cases()
        index = self.find_case_index(cases, case_id)

        if index is None:
            return False

        del cases[index]
        self.write_cases(cases, changed=set())
        return True

    @classmethod
    def create_new(
        cls,
        file_path: Path,
        cases: list[ValidationCase],
        nested_splits: bool = False,
    ) -> "ValidationFileWriter":
        """Create a new validation file with the given cases.

        Args:
            file_path: Path for the new file.
            cases: Initial list of validation cases.
            nested_splits: Whether to use nested split format for YAML/JSON.

        Returns:
            A new ValidationFileWriter instance.

        Raises:
            FileExistsError: If the file already exists.
        """
        file_path = file_path.resolve()
        if file_path.exists():
            raise FileExistsError(f"File already exists: {file_path}")

        file_path.parent.mkdir(parents=True, exist_ok=True)

        # Detect format and create file
        suffix = file_path.suffix.lower()
        case_dicts = [c.model_dump(exclude_none=True) for c in cases]

        if suffix == ".csv":
            _write_csv_file(file_path, case_dicts)

        elif suffix in {".yaml", ".yml", ".json"}:
            data = _unflatten_columns(case_dicts)
            if nested_splits and data:
                data = _nest_by_splits(data)

            with open(file_path, "w") as f:
                if suffix in {".yaml", ".yml"}:
                    yaml.safe_dump(data, f, default_flow_style=False, sort_keys=False)
                else:
                    json.dump(data, f, indent=2)

        elif suffix == ".jsonl":
            data = _unflatten_columns(case_dicts)
            with open(file_path, "w") as f:
                for case_dict in data:
                    f.write(json.dumps(case_dict) + "\n")
        else:
            raise ValueError(f"Unsupported file format: {suffix}")

        return cls(file_path)
