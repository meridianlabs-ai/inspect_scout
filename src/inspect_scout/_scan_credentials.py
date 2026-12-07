"""Credentials for the models of a resumed scan.

A scan's spec records the credentials in model args, request headers and base
URLs as redacted, so models created from it can't send requests. The ones in
model args and request headers can be supplied again.
"""

from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple, TypeAlias

from inspect_ai._util.config import resolve_args
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.redact import is_redacted_url, redacted_names
from inspect_ai.model import GenerateConfig
from inspect_ai.model._model import Model
from inspect_ai.model._model_config import ModelConfig
from inspect_ai.tool._tool_info import REDACTED

ModelRolesConfig = dict[str, ModelConfig | list[ModelConfig]]

RoleCredentials: TypeAlias = Mapping[
    str, str | Model | ModelConfig | Sequence[str | Model | ModelConfig]
]
"""For each role name, where a resume reads that role's credentials from.

Only the headers and model args of a `Model` or `ModelConfig` are read, and no
model is created. A model name gives no values. A list of one is read as its
item; more are not supported for a role with redacted credentials.
"""


class ScanModels(NamedTuple):
    """The model settings of a scan spec."""

    model: ModelConfig | None
    generate_config: GenerateConfig | None
    """Scan-level config, which the scan's model is called with."""
    model_roles: ModelRolesConfig | None


def fill_scan_credentials(
    logged: ScanModels,
    extra_headers: Mapping[str, str] | None,
    model_args: Mapping[str, Any] | str | None,
    model_roles: RoleCredentials | None,
) -> ScanModels:
    """Model settings of a scan spec, with redacted credentials supplied again.

    A redacted value takes the supplied value of the same name. Nothing else
    the spec recorded changes, and a supplied value that matches no redacted
    value is not used.

    Args:
        logged: Model settings read from the scan spec.
        extra_headers: Request headers for the scan's model (its own config
            and the scan-level config).
        model_args: Model args for the scan's model (or a path to a JSON or
            YAML config file with them).
        model_roles: Headers and model args for the role of the same name.

    Returns:
        The model settings to create the scan's models from.

    Raises:
        PrerequisiteError: If credentials are still redacted.
    """
    model_args = _read_model_args(model_args)
    filled = ScanModels(
        model=_fill_model(logged.model, extra_headers, model_args)
        if logged.model
        else None,
        generate_config=_fill_headers(logged.generate_config, extra_headers)
        if logged.generate_config
        else None,
        model_roles=_fill_model_roles(logged.model_roles, model_roles),
    )
    _refuse_redacted(filled)
    return filled


def _read_model_args(model_args: Mapping[str, Any] | str | None) -> Mapping[str, Any]:
    if not isinstance(model_args, str):
        return model_args or {}
    try:
        return resolve_args(model_args)
    except Exception:
        # neither the reader's error (it quotes the file) nor the text given
        # (it may be the args themselves) is shown: both can hold credentials
        raise PrerequisiteError(
            "Could not read `model_args`: pass a dictionary, or the path of a "
            "JSON or YAML file that holds a mapping."
        ) from None


def _fill_redacted(
    logged: dict[str, Any], supplied: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Copy of `logged` with its redacted values taken from `supplied`.

    Values are matched by name (ignoring case) at the same place in nested
    dicts. Nothing else in `logged` changes, and a name that only `supplied`
    has is not added. A redacted value inside a list is not filled: its items
    have no names to match.

    This is `fill_redacted()` of UKGovernmentBEIS/inspect_ai#6876. Use that
    one once the inspect_ai that Scout requires has it.
    """
    by_name = {
        name.lower(): value
        for name, value in (supplied or {}).items()
        if isinstance(name, str)
    }
    filled: dict[str, Any] = {}
    for name, value in logged.items():
        other = by_name.get(name.lower()) if isinstance(name, str) else None
        if isinstance(value, dict) and isinstance(other, Mapping):
            filled[name] = _fill_redacted(value, other)
        elif other is not None and isinstance(value, str) and value == REDACTED:
            filled[name] = other
        else:
            filled[name] = value
    return filled


def _fill_headers(
    config: GenerateConfig, extra_headers: Mapping[str, str] | None
) -> GenerateConfig:
    headers = config.extra_headers
    return config.model_copy(
        update={"extra_headers": _fill_redacted(headers, extra_headers)}
        if headers
        else None
    )


def _fill_model(
    logged: ModelConfig,
    extra_headers: Mapping[str, str] | None,
    model_args: Mapping[str, Any] | None,
) -> ModelConfig:
    return logged.model_copy(
        update={
            "config": _fill_headers(logged.config, extra_headers),
            "args": _fill_redacted(logged.args, model_args),
        }
    )


def _fill_model_roles(
    logged: ModelRolesConfig | None, supplied: RoleCredentials | None
) -> ModelRolesConfig | None:
    if not logged or not supplied:
        return logged
    filled = dict(logged)
    for role, config in logged.items():
        given = supplied.get(role)
        if (
            isinstance(given, Sequence)
            and not isinstance(given, str)
            and len(given) < 2
        ):
            # a list of one is its item, as when a scan records a role
            given = given[0] if given else None
        # a role with nothing redacted is left alone, whatever is supplied, and
        # a model name has no values to give
        if given is None or isinstance(given, str) or not _redacted(config):
            continue
        if isinstance(config, list) or isinstance(given, Sequence):
            raise PrerequisiteError(
                f"Credentials can't be supplied for model role '{role}': a role "
                "with more than one model is not supported."
            )
        if isinstance(given, Model):
            headers, model_args = given.config.extra_headers, given.model_args
        elif isinstance(given, ModelConfig):
            headers, model_args = given.config.extra_headers, given.args
        else:
            # what was given is not shown: it can hold credentials
            raise PrerequisiteError(
                f"Credentials can't be read for model role '{role}': pass a "
                "`Model` or a `ModelConfig`."
            )
        filled[role] = _fill_model(config, headers, model_args)
    return filled


def _redacted_headers(config: GenerateConfig) -> list[str]:
    return [f"extra_headers.{n}" for n in redacted_names(config.extra_headers)]


def _redacted(config: ModelConfig | list[ModelConfig]) -> list[str]:
    """Names of the settings whose values are redacted."""
    return [
        name
        for c in (config if isinstance(config, list) else [config])
        for name in (
            (["base_url"] if is_redacted_url(c.base_url) else [])
            + [f"model_args.{n}" for n in redacted_names(c.args)]
            + _redacted_headers(c.config)
        )
    ]


def _refuse_redacted(models: ScanModels) -> None:
    redacted = {
        f"model role '{role}'": _redacted(config)
        for role, config in (models.model_roles or {}).items()
    }
    # the scan-level config is sent with the scan's model, which a scan
    # started without a model takes from the environment
    scan_model = f"model '{models.model.model}'" if models.model else "the scan's model"
    redacted = {
        scan_model: (_redacted(models.model) if models.model else [])
        + (_redacted_headers(models.generate_config) if models.generate_config else [])
    } | redacted
    missing = [
        f"{model} ({', '.join(dict.fromkeys(names))})"
        for model, names in redacted.items()
        if names
    ]
    if missing:
        raise PrerequisiteError(
            f"Can't resume scan: credentials are redacted for {', '.join(missing)}. "
            "The scan does not record their values. Pass them again to "
            "`scan_resume()` in `extra_headers`, `model_args` or `model_roles`, or "
            "to `scout scan resume` with `--extra-headers`, `-M` or `--model-role`. "
            "A base URL, a value "
            "inside a list, and a role with more than one model can't be passed "
            "again: run the scan again."
        )
