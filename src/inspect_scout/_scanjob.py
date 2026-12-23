import copy
import inspect
import posixpath
import re
from collections.abc import Set
from functools import cache, wraps
from itertools import count
from pathlib import Path
from typing import (
    Any,
    Callable,
    Counter,
    Mapping,
    NamedTuple,
    Sequence,
    TypeAlias,
    TypedDict,
    TypeVar,
    cast,
    overload,
)

from inspect_ai._util.config import read_config_object, resolve_args
from inspect_ai._util.decorator import parse_decorators
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import file
from inspect_ai._util.module import load_module
from inspect_ai._util.package import get_installed_package_name
from inspect_ai._util.path import add_to_syspath, pretty_path
from inspect_ai._util.registry import (
    RegistryInfo,
    is_registry_object,
    registry_add,
    registry_info,
    registry_kwargs,
    registry_log_name,
    registry_lookup,
    registry_name,
    registry_params,
    registry_tag,
    registry_unqualified_name,
)
from inspect_ai.model import GenerateConfig, Model, ModelConfig, ModelRoles, get_model
from inspect_ai.model._model_config import model_config_to_model
from inspect_ai.model._util import resolve_model_roles
from jsonschema import Draft7Validator
from typing_extensions import Unpack

from inspect_scout._project import ProjectConfig
from inspect_scout._scanjob_config import ScanJobConfig
from inspect_scout._scanspec import Worklist
from inspect_scout._transcript.factory import transcripts_from
from inspect_scout._util.decorator import split_spec
from inspect_scout._util.deprecation import raise_results_error, show_results_warning
from inspect_scout._validation.types import ValidationSet
from inspect_scout._validation.validation import validation_set

from ._concurrency import _mp_common
from ._recorder.buffer import sanitize_component
from ._scanner.scanner import Scanner, scanner_create, scanner_file, scanner_version
from ._transcript.transcripts import Transcripts

_Entry = TypeVar("_Entry")

Scanners: TypeAlias = (
    Sequence["Scanner[Any] | tuple[str, Scanner[Any]]"]
    | dict[str, "Scanner[Any]"]
    | "ScanJob"
    | ScanJobConfig
)
"""Argument shape accepted by `scan`/`scan_async` for the `scanners` parameter."""


class ScanDeprecatedArgs(TypedDict, total=False):
    results: str | None


class ScanJob:
    """Scan job definition."""

    def __init__(
        self,
        *,
        transcripts: Transcripts | None = None,
        scanners: Sequence[Scanner[Any] | tuple[str, Scanner[Any]]]
        | dict[str, Scanner[Any]],
        worklist: Sequence[Worklist] | None = None,
        validation: dict[str, ValidationSet] | None = None,
        scans: str | None = None,
        model: str | Model | None = None,
        model_base_url: str | None = None,
        model_args: dict[str, Any] | None = None,
        generate_config: GenerateConfig | None = None,
        model_roles: ModelRoles | None = None,
        max_transcripts: int | None = None,
        max_processes: int | None = None,
        limit: int | None = None,
        shuffle: bool | int | None = None,
        results_buffer: int | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        log_level: str | None = None,
        name: str | None = None,
        **deprecated: Unpack[ScanDeprecatedArgs],
    ):
        # map deprecated
        results_deprecated = deprecated.get("results", None)
        if results_deprecated is not None:
            if scans is not None:
                raise_results_error()

            show_results_warning()
            scans = results_deprecated

        # save transcripts and name
        self._transcripts = transcripts
        self._worklist = worklist
        self._validation = validation
        self._name = name
        self._scans = scans
        self._model = (
            get_model(
                model,
                config=generate_config or GenerateConfig(),
                base_url=model_base_url,
                **(model_args or {}),
            )
            if model is not None
            else None
        )
        self._model_base_url = model_base_url
        self._model_args = model_args
        self._generate_config = generate_config
        self._model_roles = resolve_model_roles(model_roles)
        self._max_transcripts = max_transcripts
        self._max_processes = max_processes
        self._limit = limit
        self._shuffle = shuffle
        self._results_buffer = results_buffer
        self._tags = tags
        self._metadata = metadata
        self._log_level = log_level

        # resolve scanners and candidate names (we will ensure no duplicates)
        if isinstance(scanners, dict):
            named_scanners: list[tuple[str, Scanner[Any]]] = list(scanners.items())
        else:
            named_scanners = [
                scanner
                if isinstance(scanner, tuple)
                else (registry_unqualified_name(scanner), scanner)
                for scanner in scanners
            ]

        self._named_scanners = named_scanners
        self._project_scanners: dict[str, list[Scanner[Any]]] = {}
        self._name_scanners()

    def _job_scanner_name(self, name: str, numbered: Set[str]) -> str:
        # A saved spec uses the project's original spelling, including the
        # numbered names of project scanners that share a name.
        if name in self._project_scanners:
            return name
        base, _, suffix = name.rpartition("_")
        if base in numbered and re.fullmatch(r"[1-9][0-9]*", suffix):
            return name
        return safe_scanner_name(name)

    def _name_scanners(self) -> None:
        project = self._project_scanners
        # Names that differ only in case share a results file on
        # case-insensitive filesystems, so they are numbered like duplicates.
        groups = Counter(name.casefold() for name in project)
        numbered = {
            name
            for name, scanners in project.items()
            if len(scanners) > 1 or groups[name.casefold()] > 1
        }
        names = {
            name: self._job_scanner_name(name, numbered)
            for name, _ in self._named_scanners
        }
        given_uses = Counter(name for name, _ in self._named_scanners)
        name_uses = Counter(names[name] for name, _ in self._named_scanners)
        # A job key equal to a project key replaces that scanner even when
        # another job key normalizes to it; that other key alone would too.
        replacers = {
            names[given_name]: given_name
            for given_name, _ in self._named_scanners
            if names[given_name] in project
            and (
                given_uses[given_name] == 1
                if given_name == names[given_name]
                else name_uses[names[given_name]] == 1
            )
        }
        job_scanners_by_key = dict(self._named_scanners)
        replacements = {
            name: job_scanners_by_key[given_name]
            for name, given_name in replacers.items()
        }

        # A replayed spec repeats the project's own entries; only when two of
        # them replace one case group does that need telling apart.
        replaced_groups = Counter(name.casefold() for name in replacements)
        repeats = {
            name
            for name, scanner in replacements.items()
            if replaced_groups[name.casefold()] > 1
            and len(project[name]) == 1
            and _scanner_identity(project[name][0]) == _scanner_identity(scanner)
        }
        repeated = {replacers[name] for name in repeats}
        replacements = {
            name: scanner
            for name, scanner in replacements.items()
            if name not in repeats
        }
        replacers = {
            name: given_name
            for name, given_name in replacers.items()
            if name not in repeats
        }
        conflict = next(
            (
                sorted(name for name in replacements if name.casefold() == group)
                for group, uses in Counter(
                    name.casefold() for name in replacements
                ).items()
                if uses > 1
            ),
            None,
        )
        if conflict:
            raise PrerequisiteError(
                f"The scan job entries {[replacers[name] for name in conflict]} "
                f"replace project scanners {conflict}, whose names differ only in "
                "case, so their results would share one file. Rename or remove one "
                "of these scan job entries."
            )

        # Cached for this pass only: numbering probes the same names many times.
        storage_keys = cache(_storage_keys)
        named_scanners = [
            (given_name, scanner)
            for given_name, scanner in self._named_scanners
            if given_name not in repeated
        ]
        name_counts = Counter(names[name].casefold() for name, _ in named_scanners)
        taken = {
            key
            for name in [*(names[name] for name, _ in named_scanners), *project]
            for key in storage_keys(name)
        }
        job_scanners: dict[str, Scanner[Any]] = {}
        job_names: dict[str, str] = {}
        for given_name, scanner in named_scanners:
            name = names[given_name]
            if name in project:
                collides = replacers.get(name) != given_name
            else:
                collides = name_counts[name.casefold()] > 1 or name.casefold() in groups
            if collides:
                name = _numbered_name(
                    safe_scanner_name(given_name), taken, storage_keys
                )
                taken.update(storage_keys(name))

            job_scanners[name] = scanner
            job_names[name] = given_name

        # Project scanners get numbers clear of the names that are stored, not
        # of job names that were renumbered, so a re-run finds the same numbers.
        taken = {
            key for name in [*job_scanners, *project] for key in storage_keys(name)
        }
        # A project key belongs to its own entry, so another entry never reuses it.
        own_identities = {
            name: _scanner_identity(scanner)
            for name, scanner in job_scanners.items()
            if job_names[name] == name and name not in project
        }
        unnumbered = {name.casefold() for name in replacements}
        project_scanners: dict[str, Scanner[Any]] = {}
        numbered_names: dict[str, str] = {}
        for given_name, scanners in project.items():
            if given_name in replacements or (
                len(scanners) == 1 and given_name.casefold() not in unnumbered
            ):
                unnumbered.add(given_name.casefold())
                project_scanners[given_name] = scanners[0]
                continue

            for scanner in scanners:
                identity = _scanner_identity(scanner)
                same_scanner = {
                    name
                    for name, candidate in own_identities.items()
                    if candidate == identity
                }
                reusable = same_scanner - numbered_names.keys()
                name = _numbered_name(given_name, taken, storage_keys, reusable)
                taken.update(storage_keys(name))
                project_scanners[name] = scanner
                numbered_names[name] = given_name

        self._scanners = {**project_scanners, **job_scanners}
        self._given_names = {
            **{name: name for name in project_scanners},
            **job_names,
            **numbered_names,
        }

    @staticmethod
    def from_config(config: ScanJobConfig) -> "ScanJob":
        from inspect_scout._scancontext import (
            scanners_from_spec_dict,
            scanners_from_spec_list,
        )

        # base config
        kwargs = config.model_dump(exclude_none=True)

        # realize model_args
        if isinstance(config.model_args, str):
            kwargs["model_args"] = resolve_args(config.model_args)

        # realize scanners
        if isinstance(config.scanners, list):
            kwargs["scanners"] = scanners_from_spec_list(config.scanners)
        elif isinstance(config.scanners, dict):
            kwargs["scanners"] = scanners_from_spec_dict(config.scanners)

        # realize transcripts
        filters = (
            [config.filter] if isinstance(config.filter, str) else list(config.filter)
        )
        kwargs.pop("filter", None)
        if config.transcripts is not None:
            transcripts = transcripts_from(config.transcripts)
            for clause in filters:
                transcripts = transcripts.where(clause)
            kwargs["transcripts"] = transcripts
        elif filters:
            raise PrerequisiteError(
                "Scan job config specifies 'filter' without 'transcripts'. "
                "Define 'transcripts' in the config (without overriding it via "
                "'-T'/'transcripts='), or remove 'filter' from the config and "
                "apply it to the transcripts source instead."
            )

        # keep Worklist objects (model_dump made them dicts)
        if config.worklist is not None:
            kwargs["worklist"] = config.worklist

        # realize validation
        if config.validation is not None:
            kwargs["validation"] = _validation_from_config(config.validation)

        # realize generate_config
        if config.generate_config is not None:
            kwargs["generate_config"] = GenerateConfig.model_validate(
                config.generate_config
            )

        return ScanJob(**kwargs)

    @property
    def name(self) -> str | None:
        """Name of scan job (defaults to @scanjob function name)."""
        if self._name is not None:
            return self._name
        elif is_registry_object(self):
            return registry_info(self).name
        else:
            return None

    @property
    def transcripts(self) -> Transcripts | None:
        """Trasnscripts to scan."""
        return self._transcripts

    @property
    def worklist(self) -> Sequence[Worklist] | None:
        """Transcript ids to process for each scanner (defaults to processing all transcripts)."""
        return self._worklist

    @property
    def validation(self) -> dict[str, ValidationSet] | None:
        """Validation cases to apply."""
        return self._validation

    @property
    def scanners(self) -> dict[str, Scanner[Any]]:
        """Scanners to apply to transcripts."""
        return self._scanners

    @property
    def scans(self) -> str | None:
        """Location to write scan results (filesystem or S3 bucket). Defaults to "./scans"."""
        return self._scans

    @property
    def model(self) -> Model | None:
        """Model to use for scanning by default (individual scanners can always call `get_model()` to us arbitrary models).

        If not specified use the value of the SCOUT_SCAN_MODEL environment variable.
        """
        return self._model

    @property
    def model_base_url(self) -> str | None:
        """Base URL for communicating with the model API."""
        return self._model_base_url

    @property
    def model_args(self) -> dict[str, Any] | None:
        """Model creation args (as a dictionary or as a path to a JSON or YAML config file)."""
        return self._model_args

    @property
    def generate_config(self) -> GenerateConfig | None:
        """`GenerationConfig` for calls to the model."""
        return self._generate_config

    @property
    def model_roles(self) -> dict[str, Model | list[Model]] | None:
        """Named roles for use in `get_model()`."""
        return self._model_roles

    @property
    def max_transcripts(self) -> int | None:
        """Sets the number of scan workers: `max_transcripts` x scanners. A worker scans one whole transcript or one loader item (this also serves as the default value for `max_connections`). Defaults to 25."""
        return self._max_transcripts

    @property
    def max_processes(self) -> int | None:
        """The maximum number of concurrent processes (for multiproccesing). Defaults to 4."""
        return self._max_processes

    @property
    def limit(self) -> int | None:
        """Limit the number of transcripts processed."""
        return self._limit

    @property
    def shuffle(self) -> bool | int | None:
        """Shuffle the order of transcripts (pass an `int` to set a seed for shuffling)."""
        return self._shuffle

    @property
    def results_buffer(self) -> int | None:
        """Sync in-progress results to the scan location every N recorded results (defaults to no periodic sync)."""
        return self._results_buffer

    @property
    def tags(self) -> list[str] | None:
        """One or more tags for this scan."""
        return self._tags

    @property
    def metadata(self) -> dict[str, Any] | None:
        """Metadata for this scan."""
        return self._metadata

    @property
    def log_level(self) -> str | None:
        """Level for logging to the console: "debug", "http", "sandbox", "info", "warning", "error", "critical", or "notset" (defaults to "warning")."""
        return self._log_level


ScanJobType = TypeVar("ScanJobType", bound=Callable[..., ScanJob])

SCANJOB_FILE_ATTR = "__scanjob_file__"


@overload
def scanjob(func: ScanJobType) -> ScanJobType: ...


@overload
def scanjob(
    *,
    name: str | None = ...,
) -> Callable[[ScanJobType], ScanJobType]: ...


def scanjob(
    func: ScanJobType | None = None, *, name: str | None = None
) -> ScanJobType | Callable[[ScanJobType], ScanJobType]:
    r"""Decorator for registering scan jobs.

    Args:
      func: Function returning `ScanJob`.
      name: Optional name for scanjob (defaults to function name).

    Returns:
        ScanJob with registry attributes.
    """

    def create_scanjob_wrapper(scanjob_type: ScanJobType) -> ScanJobType:
        # Get the name and parameters of the task
        scanjob_name = registry_name(scanjob_type, name or scanjob_type.__name__)
        params = list(inspect.signature(scanjob_type).parameters.keys())

        # Create and return the wrapper function
        @wraps(scanjob_type)
        def wrapper(*w_args: Any, **w_kwargs: Any) -> ScanJob:
            # Create the scanjob
            scanjob_instance = scanjob_type(*w_args, **w_kwargs)

            # Tag the task with registry information
            registry_tag(
                scanjob_type,
                scanjob_instance,
                RegistryInfo(
                    type="scanjob",
                    name=scanjob_name,
                    metadata=dict(params=params),
                ),
                *w_args,
                **w_kwargs,
            )

            # if its not from an installed package then it is a "local"
            # module import, so set its task file and run dir
            if get_installed_package_name(scanjob_type) is None:
                file = inspect.getfile(scanjob_type)
                if file:
                    setattr(scanjob_instance, SCANJOB_FILE_ATTR, Path(file).as_posix())

            # Return the task instance
            return scanjob_instance

        # functools.wraps overrides the return type annotation of the inner function, so
        # we explicitly set it again
        wrapper.__annotations__["return"] = ScanJob

        # Register the task and return the wrapper
        wrapped_scanjob_type = cast(ScanJobType, wrapper)
        registry_add(
            wrapped_scanjob_type,
            RegistryInfo(
                type="scanjob",
                name=scanjob_name,
                metadata=(dict(params=params)),
            ),
        )
        return wrapped_scanjob_type

    if func:
        return create_scanjob_wrapper(func)
    else:
        # The decorator was used with arguments: @scanjob(name="foo")
        def decorator(func: ScanJobType) -> ScanJobType:
            return create_scanjob_wrapper(func)

        return decorator


def scanjob_from_cli_spec(spec: str, scanjob_args: dict[str, Any]) -> ScanJob | None:
    # only look if its a package reference
    if "/" not in spec:
        return None

    # scan job in registry
    o = registry_lookup("scanjob", spec)
    if o is not None:
        return scanjob_create(spec, scanjob_args)

    # scanner in registry
    o = registry_lookup("scanner", spec)
    if o is not None:
        scanner = scanner_create(spec, scanjob_args)
        return ScanJob(transcripts=None, scanners=[scanner])

    # nothing
    return None


def scanjob_from_file(file: str, scanjob_args: dict[str, Any]) -> ScanJob | None:
    # split out name
    file, job = split_spec(file)

    # compute path
    scanjob_path = Path(file).resolve()

    # check for existence
    if not scanjob_path.exists():
        raise PrerequisiteError(f"The file '{pretty_path(file)}' does not exist.")

    # load from config or python decorated functions
    if scanjob_path.suffix in [".json", ".yml", ".yaml"]:
        return scanjob_from_config_file(scanjob_path)
    else:
        # add scanjob directory to sys.path for imports
        scanjob_dir = scanjob_path.parent.as_posix()

        with add_to_syspath(scanjob_dir):
            load_module(scanjob_path)
            decorator_names = [
                deco[0] for deco in parse_decorators(scanjob_path, "scanjob")
            ]

            if job is not None and job in decorator_names:
                job_name = job
            elif len(decorator_names) > 1:
                raise PrerequisiteError(
                    f"More than one @scanjob decorated function found in '{file}. Please use file@job to designate a specific job"
                )
            elif job is None and len(decorator_names) == 1:
                job_name = decorator_names[0]
            else:
                return None

            _mp_common.register_plugin_directory(scanjob_dir)
            return scanjob_create(job_name, scanjob_args)


def scanjob_create(name: str, params: dict[str, Any]) -> ScanJob:
    obj = registry_lookup("scanjob", name)
    assert callable(obj)
    kwargs = registry_kwargs(**params)
    return cast(ScanJob, obj(**kwargs))


def scanjob_from_config_file(config: Path) -> ScanJob:
    # read config object
    with file(config.as_posix(), "r") as f:
        scanjob_config = read_config_object(f.read())

    # validate schema before deserializing
    schema = ScanJobConfig.model_json_schema(mode="validation")
    validator = Draft7Validator(schema)
    errors = list(validator.iter_errors(scanjob_config))
    if errors:
        message = "\n".join(
            [
                f"Found validation errors parsing scan job config from {pretty_path(config.as_posix())}:"
            ]
            + [f"- {error.message}" for error in errors]
        )
        raise PrerequisiteError(message)

    return ScanJob.from_config(ScanJobConfig.model_validate(scanjob_config))


def safe_scanner_name(scanner: str, max_length: int = 55) -> str:
    """
    Convert scanner name to a safe identifier for filesystems and SQL table names.

    Args:
        scanner: The scanner name to sanitize
        max_length: Maximum length for the result (default: 55 as there could be a
            disambiguating suffix and PostgreSQL limits table names to 63)

    Returns:
        A lowercase string with only alphanumeric characters and underscores

    Raises:
        ValueError: If the result would be empty or invalid
    """
    if not scanner or not scanner.strip():
        raise ValueError("Scanner name cannot be empty")

    # Replace any non-alphanumeric character with underscore
    safe = re.sub(r"[^a-zA-Z0-9]+", "_", scanner)

    # Convert to lowercase
    safe = safe.lower()

    # Remove leading/trailing underscores
    safe = safe.strip("_")

    # Ensure it doesn't start with a number
    if safe and safe[0].isdigit():
        safe = "scanner_" + safe

    # Truncate to max_length
    safe = safe[:max_length]

    # Check for SQL reserved words (simplified example)
    sql_reserved = {"select", "table", "from", "where", "insert", "delete"}
    if safe in sql_reserved:
        safe = f"scanner_{safe}"

    if not safe:
        raise ValueError(f"Cannot create safe name from: {scanner}")

    return safe


def _numbered_name(
    name: str,
    taken: Set[tuple[str, str]],
    storage_keys: Callable[[str], tuple[tuple[str, str], ...]],
    reusable: Set[str] = frozenset(),
) -> str:
    return next(
        numbered
        for numbered in (f"{name}_{number}" for number in count(1))
        if taken.isdisjoint(storage_keys(numbered)) or numbered in reusable
    )


def _storage_keys(name: str) -> tuple[tuple[str, str], ...]:
    """Keys of the buffer and the file that store a scanner's results, as compared on any filesystem."""
    return (
        ("buffer", sanitize_component(name).casefold()),
        ("file", posixpath.normpath(f"{name}.parquet").casefold()),
    )


class _ScannerIdentity(NamedTuple):
    name: str
    file: str | None
    version: int
    params: dict[str, Any]


def _scanner_identity(scanner: Scanner[Any]) -> _ScannerIdentity:
    return _ScannerIdentity(
        name=registry_log_name(scanner),
        file=scanner_file(scanner),
        version=scanner_version(scanner),
        params=_typed(registry_params(scanner)),
    )


def _typed(value: Any) -> Any:
    """`value` with booleans told apart from the numbers they equal."""
    match value:
        case bool():
            return (bool, value)
        case dict():
            return {key: _typed(item) for key, item in value.items()}
        case list() | tuple():
            return [_typed(item) for item in value]
        case _:
            return value


def entries_by_scanner(
    entries: Mapping[str, _Entry], given_names: Mapping[str, str]
) -> dict[str, _Entry]:
    """Key entries by the stored name of their scanner.

    A name that a scanner is stored under but was not given, such as a number,
    selects that scanner even when another scanner was given that name.
    A match by stored name wins over the given name, and that over another form.
    """
    by_stored_name: dict[str, _Entry] = {}
    by_given_name: dict[str, _Entry] = {}
    by_other_form: dict[str, _Entry] = {}

    for name, entry in entries.items():
        given_this_name = [
            stored for stored, given in given_names.items() if given == name
        ]

        if given_names.get(name, name) != name:
            by_stored_name[name] = entry
        elif given_this_name:
            by_given_name.update(dict.fromkeys(given_this_name, entry))
        else:
            same_form = _scanners_with_same_form(name, given_names)
            by_other_form.update(dict.fromkeys(same_form or [name], entry))

    return {**by_other_form, **by_given_name, **by_stored_name}


def _scanners_with_same_form(name: str, given_names: Mapping[str, str]) -> list[str]:
    forms = {name, _safe_form(name)}

    return [
        stored
        for stored, given in given_names.items()
        if forms & {stored, _safe_form(given)}
    ]


def _safe_form(name: str) -> str:
    try:
        return safe_scanner_name(name)
    except ValueError:
        return name


def _validation_from_config(
    validation: dict[str, str | ValidationSet],
) -> dict[str, ValidationSet]:
    return {
        k: v if isinstance(v, ValidationSet) else validation_set(v)
        for k, v in validation.items()
    }


# ---------------------------------------------------------------------------
# Project-to-ScanJob merging
# ---------------------------------------------------------------------------


def copy_scanjob(scanjob: ScanJob) -> ScanJob:
    """Return a per-call copy of `scanjob` so merges and scan overrides do not mutate it."""
    cloned = copy.copy(scanjob)
    if scanjob._generate_config is not None:
        cloned._generate_config = scanjob._generate_config.model_copy()
    return cloned


def merge_project_into_scanjob(proj: "ProjectConfig", scanjob: ScanJob) -> None:
    """Merge project defaults into a ScanJob (mutates scanjob in place).

    - Simple fields: project value used as fallback when scanjob value is None
    - Union fields: worklist, validation, scanners, tags, metadata combined
    - generate_config: Uses GenerateConfig.merge()

    Args:
        proj: The project configuration providing defaults.
        scanjob: The ScanJob to merge into (modified in place).
    """
    _apply_simple_fallbacks(proj, scanjob)
    _merge_name(proj, scanjob)
    _merge_transcripts(proj, scanjob)
    _merge_worklist(proj, scanjob)
    _merge_scanners(proj, scanjob)
    _merge_validation(proj, scanjob)
    _merge_model(proj, scanjob)
    _merge_tags(proj, scanjob)
    _merge_metadata(proj, scanjob)


def _merge_name(proj: "ProjectConfig", scanjob: ScanJob) -> None:
    if scanjob.name is None:
        scanjob._name = proj.name or Path.cwd().name


def _merge_model(proj: "ProjectConfig", scanjob: ScanJob) -> None:
    if scanjob._model is None and proj.model is not None:
        scanjob._model_base_url = proj.model_base_url
        scanjob._model_args = (
            resolve_args(proj.model_args)
            if isinstance(proj.model_args, str)
            else proj.model_args
        )
        scanjob._generate_config = proj.generate_config

        scanjob._model = get_model(
            proj.model,
            config=scanjob._generate_config or GenerateConfig(),
            base_url=scanjob._model_base_url,
            **(scanjob._model_args or {}),
        )


def project_model_roles(proj: "ProjectConfig") -> ModelRoles | None:
    """Realize a project's model roles, if any."""
    return (
        {
            role: model_config_to_model(model)
            if isinstance(model, ModelConfig)
            else model
            for role, model in proj.model_roles.items()
        }
        if proj.model_roles is not None
        else None
    )


def _apply_simple_fallbacks(proj: "ProjectConfig", scanjob: ScanJob) -> None:
    """Apply project values as fallbacks for simple fields."""
    # Results
    if scanjob._scans is None and proj.scans is not None:
        scanjob._scans = proj.scans

    # Note: Model fields are handled by _merge_model() which treats the model
    # configuration as an atomic unit (model + base_url + args + generate_config)

    # Numeric/bool fields
    if scanjob._max_transcripts is None and proj.max_transcripts is not None:
        scanjob._max_transcripts = proj.max_transcripts

    if scanjob._max_processes is None and proj.max_processes is not None:
        scanjob._max_processes = proj.max_processes

    if scanjob._limit is None and proj.limit is not None:
        scanjob._limit = proj.limit

    if scanjob._shuffle is None and proj.shuffle is not None:
        scanjob._shuffle = proj.shuffle

    if scanjob._results_buffer is None and proj.results_buffer is not None:
        scanjob._results_buffer = proj.results_buffer

    if scanjob._log_level is None and proj.log_level is not None:
        scanjob._log_level = proj.log_level


def _merge_transcripts(proj: "ProjectConfig", scanjob: ScanJob) -> None:
    # Transcripts - convert string to Transcripts object and apply filter
    if scanjob._transcripts is None and proj.transcripts is not None:
        scanjob._transcripts = transcripts_from(proj.transcripts)

    # always apply project filter
    if scanjob._transcripts is not None:
        for filter in proj.filter if isinstance(proj.filter, list) else [proj.filter]:
            scanjob._transcripts = scanjob._transcripts.where(filter)


def _merge_worklist(proj: "ProjectConfig", scanjob: ScanJob) -> None:
    """Merge worklists - union of both lists."""
    if proj.worklist is None:
        return

    if scanjob._worklist is None:
        scanjob._worklist = list(proj.worklist)
    else:
        # Union: project worklist items come first, then scanjob items
        scanjob._worklist = list(proj.worklist) + list(scanjob._worklist)


def _merge_scanners(proj: "ProjectConfig", scanjob: ScanJob) -> None:
    """Merge scanners - union of dicts, scanjob wins on key conflicts."""
    if proj.scanners is None:
        return

    # Import here to avoid circular imports
    from inspect_scout._scancontext import (
        scanners_from_spec_dict,
        scanners_from_spec_list,
    )

    # Resolve project ScannerSpecs to Scanner objects
    proj_scanners_dict: dict[str, list[Scanner[Any]]] = {}
    if isinstance(proj.scanners, list):
        # Convert list to dict using scanner names from specs
        scanner_list = scanners_from_spec_list(proj.scanners)
        for spec, scanner in zip(proj.scanners, scanner_list, strict=True):
            proj_scanners_dict.setdefault(spec.name, []).append(scanner)
    else:
        for name, scanner in scanners_from_spec_dict(proj.scanners).items():
            proj_scanners_dict[name] = [scanner]

    # Merge: project scanners first, then scanjob scanners (scanjob wins on conflicts)
    scanjob._project_scanners = {**proj_scanners_dict, **scanjob._project_scanners}
    scanjob._name_scanners()


def _merge_validation(proj: "ProjectConfig", scanjob: ScanJob) -> None:
    """Merge validation - union of dicts, scanjob wins on key conflicts."""
    if proj.validation is None:
        return

    # Resolve project validation config (may be str paths or ValidationSet objects)
    resolved_proj_validation = _resolve_proj_validation_config(proj.validation)

    if scanjob._validation is None:
        scanjob._validation = resolved_proj_validation
    else:
        # Union: project first, scanjob wins on conflicts
        scanjob._validation = {**resolved_proj_validation, **scanjob._validation}


def _resolve_proj_validation_config(
    validation: dict[str, str | ValidationSet],
) -> dict[str, ValidationSet]:
    """Resolve validation config (str paths to ValidationSet objects)."""
    result: dict[str, ValidationSet] = {}
    for key, value in validation.items():
        if isinstance(value, str):
            result[key] = validation_set(value)
        else:
            result[key] = value
    return result


def _merge_tags(proj: "ProjectConfig", scanjob: ScanJob) -> None:
    """Merge tags - union with deduplication, preserving order."""
    if proj.tags is None:
        return

    if scanjob._tags is None:
        scanjob._tags = list(proj.tags)
    else:
        # Union and deduplicate while preserving order
        seen: set[str] = set()
        merged_tags: list[str] = []
        for tag in list(proj.tags) + list(scanjob._tags):
            if tag not in seen:
                seen.add(tag)
                merged_tags.append(tag)
        scanjob._tags = merged_tags


def _merge_metadata(proj: "ProjectConfig", scanjob: ScanJob) -> None:
    """Merge metadata - union of dicts, scanjob wins on key conflicts."""
    if proj.metadata is None:
        return

    if scanjob._metadata is None:
        scanjob._metadata = dict(proj.metadata)
    else:
        # Union: project first, scanjob wins on conflicts
        scanjob._metadata = {**proj.metadata, **scanjob._metadata}
