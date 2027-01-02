import types
from functools import reduce
from logging import getLogger
from typing import Any, Callable, Literal, TypeVar, cast, get_args, get_origin

import click
from click.core import ParameterSource
from inspect_ai._cli.util import (
    int_bool_or_str_flag_callback,
    int_or_bool_flag_callback,
    parse_cli_config,
    parse_model_role_cli_args,
)
from inspect_ai._util.config import parse_cli_args, resolve_args
from inspect_ai._util.constants import DEFAULT_CACHE_DAYS
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.generate_config_args import parse_extra_headers
from inspect_ai._util.logger import warn_once
from inspect_ai.model import (
    BatchConfig,
    CachePolicy,
    GenerateConfig,
    ModelRoles,
    ResponseSchema,
)
from typing_extensions import Unpack

from inspect_scout._project._project import read_project
from inspect_scout._util.type_hints import is_union_type
from inspect_scout._validation import validation_set
from inspect_scout._validation.predicates import PREDICATES, ValidationPredicate
from inspect_scout._validation.types import ValidationSet

from .._scan import _project_already_merged, scan
from .._scanjob import (
    ScanJob,
    merge_project_into_scanjob,
    project_model_roles,
    scanjob_from_cli_spec,
    scanjob_from_file,
)
from .._scanner.scanner import scanners_from_file
from .._transcript.factory import transcripts_from
from .._util.constants import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_TRANSCRIPTS,
    DEFAULT_SCANS_DIR,
)
from .common import CommonOptions, common_options, process_common_options

logger = getLogger(__name__)


class ScanGroup(click.Group):
    """Custom group that allows FILE argument when no subcommand is given."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Override parse_args to reorder arguments before parsing."""
        # Check if we have a subcommand
        if args and args[0] in self.commands:
            # Let the parent handle subcommand parsing
            return super().parse_args(ctx, args)

        # Normalize optional-value flags (--shuffle, --cache, --batch) by inserting
        # "true" after them if they don't have a value. This prevents the reordering
        # logic from incorrectly consuming positional args as their values.
        optional_value_flags = {"--shuffle", "--cache", "--batch"}

        def _looks_like_optional_flag_value(flag: str, value: str) -> bool:
            """Check if value looks like a valid value for optional-value flags."""
            if value.startswith("-"):
                return False
            lower = value.lower()
            if lower in ("true", "false"):
                return True
            try:
                int(value)
                return True
            except ValueError:
                pass
            # Config files for --cache and --batch
            if lower.endswith((".yaml", ".yml", ".json")):
                return True
            # Cache expiry such as 1h or 6M. An unknown unit is a value too, so
            # that it is rejected rather than read as FILE.
            if flag == "--cache" and _looks_like_duration(value):
                return True
            return False

        # First pass: normalize optional-value flags by inserting "true" if needed
        normalized_args: list[str] = []
        i = 0
        while i < len(args):
            arg = args[i]
            normalized_args.append(arg)
            i += 1
            # Check if this is an optional-value flag without an explicit value
            if arg in optional_value_flags:
                # If no next arg, or next arg doesn't look like a valid value, insert "true"
                if i >= len(args) or not _looks_like_optional_flag_value(arg, args[i]):
                    normalized_args.append("true")

        # Second pass: reorder args to put options before positional arguments
        # This allows: scout scan file.py -T ./logs to work correctly
        # Boolean flags (e.g. --dry-run) never take a value, so they must not
        # consume the next positional arg (e.g. FILE).
        boolean_flags = {
            opt
            for param in self.get_params(ctx)
            if isinstance(param, click.Option) and param.is_flag
            for opt in param.opts + param.secondary_opts
        }
        value_options = {
            opt
            for param in self.get_params(ctx)
            if isinstance(param, click.Option) and not param.is_flag
            for opt in param.opts
        }
        file_args: list[str] = []
        option_args = []
        i = 0
        while i < len(normalized_args):
            arg = normalized_args[i]
            # Check if this is an option (starts with -)
            if arg.startswith("-"):
                option_args.append(arg)
                i += 1
                # An option that takes a value consumes the next arg, as click does,
                # even if it starts with - (e.g. --temperature -0.5). For an unknown
                # option, check that the next arg is not a flag.
                # (--opt=value and -Tvalue already carry their value)
                if i < len(normalized_args) and (
                    arg in value_options
                    or (
                        arg not in boolean_flags
                        and "=" not in arg
                        and arg[:2] not in value_options
                        and not normalized_args[i].startswith("-")
                    )
                ):
                    option_args.append(normalized_args[i])
                    i += 1
            elif not file_args and arg in self.commands:
                # A subcommand after group options (e.g. --fail-on-error resume):
                # keep it and everything after it in order so the subcommand
                # parses its own options.
                file_args.extend(normalized_args[i:])
                break
            else:
                file_args.append(arg)
                i += 1

        # Reorder: options first, then file arguments
        reordered_args = option_args + file_args

        # Let parent parse the reordered args
        return super().parse_args(ctx, reordered_args)

    def invoke(self, ctx: click.Context) -> Any:
        # Get the unparsed args
        args = ctx.protected_args + ctx.args

        # Check if we have a subcommand
        if args and args[0] in self.commands:
            # Let the parent handle subcommand invocation
            return super().invoke(ctx)

        # No subcommand - invoke the group's callback with the args
        # The callback will get FILE from ctx.args
        with ctx:
            ctx.invoked_subcommand = None
            ctx.args = args
            return ctx.invoke(self.callback or (lambda: None), **ctx.params)


scanjob_args_option = click.option(
    "-S",
    multiple=True,
    type=str,
    envvar="SCOUT_SCAN_ARGS",
    help="One or more scanjob or scanner arguments (e.g. -S arg=value)",
)

transcripts_option = click.option(
    "-T",
    "--transcripts",
    multiple=True,
    type=str,
    envvar="SCOUT_SCAN_TRANSCRIPTS",
    help="One or more transcript sources (e.g. -T ./logs)",
)

filter_option = click.option(
    "-F",
    "--filter",
    multiple=True,
    type=str,
    envvar="SCOUT_SCAN_FILTER",
    help="One or more transcript filters (e.g. -F \"task_set = 'cybench'\")",
)

scans_option = click.option(
    "--scans",
    type=str,
    default=None,
    help="Location to write scan results to.",
    envvar="SCOUT_SCAN_SCANS",
)

results_option = click.option(
    "--results",
    type=str,
    default=None,
    hidden=True,
    envvar="SCOUT_SCAN_RESULTS",
)

worklist_option = click.option(
    "--worklist",
    type=click.Path(exists=True),
    help="Transcript ids to process for each scanner (JSON or YAML file).",
    envvar="SCOUT_SCAN_WORKLIST",
)

validation_option = click.option(
    "-V",
    "--validation",
    multiple=True,
    type=str,
    envvar="SCOUT_SCAN_VALIDATION",
    help="One or more validation sets to apply for scanners (e.g. -V myscanner:deception.csv)",
)

model_option = click.option(
    "--model",
    type=str,
    help="Model used by default for llm scanners.",
    envvar="SCOUT_SCAN_MODEL",
)

model_base_url_option = click.option(
    "--model-base-url",
    type=str,
    envvar="SCOUT_SCAN_MODEL_BASE_URL",
    help="Base URL for for model API",
)

model_args_option = click.option(
    "-M",
    multiple=True,
    type=str,
    envvar="SCOUT_SCAN_MODEL_ARGS",
    help="One or more native model arguments (e.g. -M arg=value)",
)

model_config_option = click.option(
    "--model-config",
    type=str,
    envvar="SCOUT_SCAN_MODEL_CONFIG",
    help="YAML or JSON config file with model arguments.",
)

model_role_option = click.option(
    "--model-role",
    multiple=True,
    type=str,
    envvar="SCOUT_SCAN_MODEL_ROLE",
    help='Named model role with model name or YAML/JSON config, e.g. --model-role critic=openai/gpt-4o or --model-role grader="{model: mockllm/model, temperature: 0.5}"',
)

max_transcripts_option = click.option(
    "--max-transcripts",
    type=int,
    help=f"Sets the number of scan workers: max transcripts x scanners. A worker scans one whole transcript or one loader item (defaults to {DEFAULT_MAX_TRANSCRIPTS})",
    envvar="SCOUT_SCAN_MAX_TRANSCRIPTS",
)

max_processes_option = click.option(
    "--max-processes",
    type=int,
    help="Number of worker processes. Defaults to 4.",
    envvar="SCOUT_SCAN_MAX_PROCESSES",
)

limit_option = click.option(
    "--limit",
    type=int,
    help="Limit number of transcripts to scan.",
    envvar="SCOUT_SCAN_LIMIT",
)

shuffle_option = click.option(
    "--shuffle",
    is_flag=False,
    flag_value="true",
    default=None,
    callback=int_or_bool_flag_callback(-1),
    help="Shuffle order of transcripts (pass a seed to make the order deterministic)",
    envvar=["SCOUT_SCAN_SHUFFLE"],
)

results_buffer_option = click.option(
    "--results-buffer",
    type=int,
    help="Sync in-progress results to the scan location every N recorded results so they can be inspected while the scan runs (defaults to no periodic sync).",
    envvar="SCOUT_SCAN_RESULTS_BUFFER",
)

tags_option = click.option(
    "--tags",
    type=str,
    help="Tags to associate with this scan job (comma separated)",
    envvar="SCOUT_SCAN_TAGS",
)

metadata_option = click.option(
    "--metadata",
    multiple=True,
    type=str,
    help="Metadata to associate with this scan job (more than one --metadata argument can be specified).",
    envvar="SCOUT_SCAN_METADATA",
)

cache_option = click.option(
    "--cache",
    is_flag=False,
    flag_value="true",
    default=None,
    callback=int_bool_or_str_flag_callback(DEFAULT_CACHE_DAYS, None),
    help="Policy for caching of model generations. Specify --cache to cache with 7 day expiration (7D). Specify an explicit duration (e.g. 1h, 3D, 6M) to set the expiration explicitly (durations can be expressed as s, m, h, D, W, M, or Y). Alternatively, pass the file path to a YAML or JSON config file with a full `CachePolicy` configuration.",
    envvar="SCOUT_SCAN_CACHE",
)

batch_option = click.option(
    "--batch",
    is_flag=False,
    flag_value="true",
    default=None,
    callback=int_bool_or_str_flag_callback(DEFAULT_BATCH_SIZE, None),
    help="Batch requests together to reduce API calls when using a model that supports batching (by default, no batching). Specify --batch to batch with default configuration, specify a batch size e.g. `--batch=1000` to configure batches of 1000 requests, or pass the file path to a YAML or JSON config file with batch configuration.",
    envvar="SCOUT_SCAN_BATCH",
)

max_connections_option = click.option(
    "--max-connections",
    type=int,
    help="Maximum number of concurrent connections to Model API (defaults to max_transcripts)",
    envvar="SCOUT_SCAN_MAX_CONNECTIONS",
)

max_retries_option = click.option(
    "--max-retries",
    type=int,
    help="Maximum number of times to retry model API requests (defaults to unlimited)",
    envvar="SCOUT_SCAN_MAX_RETRIES",
)

timeout_option = click.option(
    "--timeout",
    type=int,
    help="Model API request timeout in seconds (defaults to no timeout)",
    envvar="SCOUT_SCAN_TIMEOUT",
)

max_tokens_option = click.option(
    "--max-tokens",
    type=int,
    help="The maximum number of tokens that can be generated in the completion (default is model specific)",
    envvar="SCOUT_SCAN_MAX_TOKENS",
)

temperature_option = click.option(
    "--temperature",
    type=float,
    help="What sampling temperature to use, between 0 and 2. Higher values like 0.8 will make the output more random, while lower values like 0.2 will make it more focused and deterministic.",
    envvar="SCOUT_SCAN_TEMPERATURE",
)

top_p_option = click.option(
    "--top-p",
    type=float,
    help="An alternative to sampling with temperature, called nucleus sampling, where the model considers the results of the tokens with top_p probability mass.",
    envvar="SCOUT_SCAN_TOP_P",
)

top_k_option = click.option(
    "--top-k",
    type=int,
    help="Randomly sample the next word from the top_k most likely next words. Anthropic, Google, HuggingFace, and vLLM only.",
    envvar="SCOUT_SCAN_TOP_K",
)

seed_option = click.option(
    "--seed",
    type=int,
    help="Random seed. OpenAI, Google, Groq, Mistral, HuggingFace, and vLLM only.",
    envvar="SCOUT_SCAN_SEED",
)

extra_headers_option = click.option(
    "--extra-headers",
    type=str,
    help='Extra headers to send with requests, as a JSON or YAML mapping (e.g. \'{"X-Trace-Id": "abc"}\'). Not supported by all providers.',
    envvar="SCOUT_SCAN_EXTRA_HEADERS",
)


def _generate_config_choice_type(field_name: str) -> "click.ParamType[str, Any]":
    """Derive click.Choice for a GenerateConfig string-Literal field.

    Falls back to click.STRING if upstream changes the field's annotation shape
    so importing the CLI never fails; Pydantic still validates the value.
    """
    field = GenerateConfig.model_fields.get(field_name)
    if field is None:
        return click.STRING
    annotation = field.annotation
    if is_union_type(annotation):
        non_none = [arg for arg in get_args(annotation) if arg is not types.NoneType]
        if len(non_none) != 1:
            return click.STRING
        annotation = non_none[0]
    if get_origin(annotation) is Literal:
        args = get_args(annotation)
        if args and all(isinstance(arg, str) for arg in args):
            return click.Choice(args)
    return click.STRING


reasoning_effort_option = click.option(
    "--reasoning-effort",
    type=_generate_config_choice_type("reasoning_effort"),
    help="Constrains effort on reasoning. Defaults vary by provider and model and not all models support all values (please consult provider documentation for details).",
    envvar="SCOUT_SCAN_REASONING_EFFORT",
)

reasoning_tokens_option = click.option(
    "--reasoning-tokens",
    type=int,
    help="Maximum number of tokens to use for reasoning. Anthropic Claude models only.",
    envvar="SCOUT_SCAN_REASONING_TOKENS",
)

reasoning_summary_option = click.option(
    "--reasoning-summary",
    type=_generate_config_choice_type("reasoning_summary"),
    help="Provide summary of reasoning steps (OpenAI reasoning models only). Use 'auto' to access the most detailed summarizer available for the current model (defaults to 'auto' if your organization is verified by OpenAI).",
    envvar="SCOUT_SCAN_REASONING_SUMMARY",
)

reasoning_history_option = click.option(
    "--reasoning-history",
    type=_generate_config_choice_type("reasoning_history"),
    help='Include reasoning in chat message history sent to generate (defaults to "auto", which uses the recommended default for each provider)',
    envvar="SCOUT_SCAN_REASONING_HISTORY",
)

response_schema_option = click.option(
    "--response-schema",
    type=str,
    help="JSON schema for desired response format (output should still be validated). OpenAI, Google, and Mistral only.",
    envvar="SCOUT_SCAN_RESPONSE_SCHEMA",
)

dry_run_option = click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print resolved scanners and transcript counts without scanning.",
    envvar="SCOUT_SCAN_DRY_RUN",
)


SCAN_OPTIONS: list[Callable[..., Any]] = [
    scanjob_args_option,
    transcripts_option,
    filter_option,
    scans_option,
    results_option,
    worklist_option,
    validation_option,
    model_option,
    model_base_url_option,
    model_args_option,
    model_config_option,
    model_role_option,
    max_transcripts_option,
    max_processes_option,
    limit_option,
    shuffle_option,
    results_buffer_option,
    tags_option,
    metadata_option,
    cache_option,
    batch_option,
    max_connections_option,
    max_retries_option,
    timeout_option,
    max_tokens_option,
    temperature_option,
    top_p_option,
    top_k_option,
    seed_option,
    extra_headers_option,
    reasoning_effort_option,
    reasoning_tokens_option,
    reasoning_summary_option,
    reasoning_history_option,
    response_schema_option,
    dry_run_option,
]


F = TypeVar("F", bound=Callable[..., Any])


def scan_options(func: F) -> F:
    """Apply all scan command click options to ``func``."""
    for option in reversed(SCAN_OPTIONS):
        func = cast(F, option(func))
    return func


@click.group(
    name="scan",
    cls=ScanGroup,
    invoke_without_command=True,
    context_settings={"allow_extra_args": True},
)
@scan_options
@common_options
@click.pass_context
def scan_command(
    ctx: click.Context,
    s: tuple[str, ...],
    transcripts: tuple[str, ...],
    filter: tuple[str, ...],
    scans: str | None,
    results: str | None,
    worklist: str | None,
    validation: tuple[str, ...] | None,
    model: str | None,
    model_base_url: str | None,
    m: tuple[str, ...] | None,
    model_config: str | None,
    model_role: tuple[str, ...] | None,
    max_transcripts: int | None,
    max_processes: int | None,
    limit: int | None,
    shuffle: int | None,
    results_buffer: int | None,
    tags: str | None,
    metadata: tuple[str, ...] | None,
    cache: int | str | None,
    batch: int | str | None,
    max_retries: int | None,
    timeout: int | None,
    max_connections: int | None,
    max_tokens: int | None,
    temperature: float | None,
    top_p: float | None,
    top_k: int | None,
    seed: int | None,
    extra_headers: str | None,
    reasoning_effort: Literal[
        "none", "minimal", "low", "medium", "high", "xhigh", "max"
    ]
    | None,
    reasoning_tokens: int | None,
    reasoning_summary: Literal["none", "concise", "detailed", "auto"] | None,
    reasoning_history: Literal["none", "all", "last", "auto"] | None,
    response_schema: str | None,
    dry_run: bool,
    **common: Unpack[CommonOptions],
) -> None:
    """Scan transcripts and read results.

    Pass a FILE which is either a Python script that contains @scanner or @scanjob decorated functions or a config file (YAML or JSON) that adheres to the `ScanJobConfig` schema.
    """
    # if this was a subcommand then allow it to execute
    if ctx.invoked_subcommand is not None:
        return

    # Process common options. Defer logging init: scan resolves a more specific
    # log level from the scanjob config below and initializes logging itself.
    process_common_options(ctx, common, init_logging=False)

    # Handle deprecated --results option
    if results is not None:
        warn_once(
            logger, "CLI option '--results' is deprecated, please use '--scans' instead"
        )
        if scans is not None:
            raise click.UsageError("Cannot specify both --scans and --results")
        scans = results

    # Apply default for scans
    if scans is None:
        scans = DEFAULT_SCANS_DIR

    # Get the file argument from extra args
    if not ctx.args or len(ctx.args) == 0:
        raise click.UsageError("Missing argument 'FILE'.")
    file = ctx.args[0]

    # resolve scanjobs
    scanjob_args = parse_cli_args(s)

    # see if it is a package reference
    scanjob = scanjob_from_cli_spec(file, scanjob_args)
    if scanjob is None:
        # now check for a scanjob file (.py or .yaml)
        scanjob = scanjob_from_file(file, scanjob_args)
        if scanjob is None:
            # now check for a .py file with scanners
            scanners = scanners_from_file(file, scanjob_args)
            if len(scanners) == 0:
                raise PrerequisiteError(
                    f"No @scanjob or @scanner decorated functions found in '{file}'"
                )
            else:
                scanjob = ScanJob(transcripts=None, scanners=scanners)

    # need to resolve project against scanjob here so it can override env vars
    project = read_project()
    explicit_model = ctx.get_parameter_source("model") == ParameterSource.COMMANDLINE
    merge_project_into_scanjob(
        project, scanjob, model=model if explicit_model else None
    )

    # resolve transcripts from cli/env
    tx = transcripts_from(transcripts) if len(transcripts) > 0 else None

    # tx might have been from env so enable it to be overridden by project/scanjob
    tx = resolve_scan_option(ctx, "transcripts", tx, scanjob.transcripts)

    if tx is not None:
        tx = reduce(lambda t, f: t.where(f), filter, tx)

    # resolve some options
    scans = resolve_scan_option(ctx, "scans", scans, scanjob.scans)
    scan_worklist = cast(
        str | None,
        resolve_scan_option(ctx, "worklist", worklist, scanjob.worklist),
    )

    # parse validation
    parsed_validation = _parse_validation(validation)
    scan_validation = cast(
        ValidationSet | dict[str, ValidationSet] | None,
        resolve_scan_option(ctx, "validation", parsed_validation, scanjob.validation),
    )

    # model
    scan_model = cast(
        str | None,
        resolve_scan_option(ctx, "model", model, scanjob.model),
    )
    scan_model_base_url = resolve_scan_option(
        ctx, "model_base_url", model_base_url, scanjob.model_base_url
    )
    scan_model_args = resolve_scan_option_multi(
        ctx,
        ["m", "model_config"],
        parse_cli_config(m, model_config),
        scanjob.model_args,
    )
    # choose the source before parsing it (parsing can load a provider): the
    # flag, then the job's roles (None leaves them to scan()), then the
    # project's roles from this project read, then the environment; {} when
    # none has roles, so scan() does not read the project again
    model_role_source = ctx.get_parameter_source("model_role")
    if model_role_source == ParameterSource.ENVIRONMENT:
        _scan_environment_variable_warning("model_role")
    scan_model_roles: ModelRoles | None = None
    if model_role_source == ParameterSource.COMMANDLINE:
        if any("=" not in binding for binding in model_role or ()):
            raise click.BadParameter(
                "Expected role=model, e.g. --model-role grader=openai/gpt-4o.",
                param_hint="'--model-role'",
            )
        scan_model_roles = parse_model_role_cli_args(model_role)
    elif scanjob.model_roles is None:
        if project.model_roles is not None:
            scan_model_roles = project_model_roles(project)
        else:
            scan_model_roles = parse_model_role_cli_args(model_role)

    # resolve cache
    cache_config: bool | CachePolicy | None = None
    match cache:
        case str():
            policy = CachePolicy.from_string(cache)
            if policy is not None:
                cache_config = policy
            else:
                try:
                    cache_config = CachePolicy.model_validate(resolve_args(cache))
                except PrerequisiteError:
                    if not _looks_like_duration(cache):
                        raise
                    # not a config file either, so report it as an expiry
                    raise click.BadParameter(
                        f"'{cache}' is not a valid expiry. Use a number followed by "
                        "s, m, h, D, W, M or Y (e.g. 1h).",
                        param_hint="'--cache'",
                    ) from None
        case int():
            cache_config = CachePolicy(expiry=f"{cache}D")
        case _:
            cache_config = cache
    if scanjob.generate_config is not None:
        cache_config = cast(
            bool | CachePolicy | None,
            resolve_scan_option(
                ctx, "cache", cache_config, scanjob.generate_config.cache
            ),
        )

    # resolve batch
    if isinstance(batch, str):
        batch_config: bool | int | BatchConfig | None = BatchConfig.model_validate(
            resolve_args(batch)
        )
    else:
        batch_config = batch
    if scanjob.generate_config is not None:
        batch_config = cast(
            bool | int | BatchConfig | None,
            resolve_scan_option(
                ctx, "batch", batch_config, scanjob.generate_config.batch
            ),
        )

    # resolve model config
    scanjob_model_config = scanjob.generate_config or GenerateConfig()
    scan_model_config = GenerateConfig(
        max_retries=resolve_scan_option(
            ctx, "max_retries", max_retries, scanjob_model_config.max_retries
        ),
        timeout=resolve_scan_option(
            ctx, "timeout", timeout, scanjob_model_config.timeout
        ),
        max_connections=resolve_scan_option(
            ctx,
            "max_connections",
            max_connections,
            scanjob_model_config.max_connections,
        ),
        cache=cache_config,
        batch=batch_config,
        max_tokens=resolve_scan_option(
            ctx, "max_tokens", max_tokens, scanjob_model_config.max_tokens
        ),
        temperature=resolve_scan_option(
            ctx, "temperature", temperature, scanjob_model_config.temperature
        ),
        top_p=resolve_scan_option(ctx, "top_p", top_p, scanjob_model_config.top_p),
        top_k=resolve_scan_option(ctx, "top_k", top_k, scanjob_model_config.top_k),
        seed=resolve_scan_option(ctx, "seed", seed, scanjob_model_config.seed),
        extra_headers=resolve_scan_option(
            ctx,
            "extra_headers",
            extra_headers_from_option(ctx, extra_headers),
            scanjob_model_config.extra_headers,
        ),
        reasoning_effort=resolve_scan_option(
            ctx,
            "reasoning_effort",
            reasoning_effort,
            scanjob_model_config.reasoning_effort,
        ),
        reasoning_tokens=resolve_scan_option(
            ctx,
            "reasoning_tokens",
            reasoning_tokens,
            scanjob_model_config.reasoning_tokens,
        ),
        reasoning_summary=resolve_scan_option(
            ctx,
            "reasoning_summary",
            reasoning_summary,
            scanjob_model_config.reasoning_summary,
        ),
        reasoning_history=resolve_scan_option(
            ctx,
            "reasoning_history",
            reasoning_history,
            scanjob_model_config.reasoning_history,
        ),
        response_schema=resolve_scan_option(
            ctx,
            "response_schema",
            ResponseSchema.model_validate_json(response_schema)
            if response_schema is not None
            else None,
            scanjob_model_config.response_schema,
        ),
    )

    scan_max_transcripts = resolve_scan_option(
        ctx, "max_transcripts", max_transcripts, scanjob.max_transcripts
    )
    scan_max_processes = resolve_scan_option(
        ctx, "max_processes", max_processes, scanjob.max_processes
    )
    scan_limit = resolve_scan_option(ctx, "limit", limit, scanjob.limit)
    scan_results_buffer = resolve_scan_option(
        ctx, "results_buffer", results_buffer, scanjob.results_buffer
    )

    # shuffle
    if shuffle == -1:
        scan_shuffle: Literal[True] | int | None = True
    elif shuffle == 0:
        scan_shuffle = None
    else:
        scan_shuffle = shuffle
    scan_shuffle = resolve_scan_option(ctx, "shuffle", scan_shuffle, scanjob.shuffle)

    # tags and metadata
    scan_tags = resolve_scan_option(
        ctx, "tags", _parse_comma_separated(tags), scanjob.tags
    )
    scan_metadata = resolve_scan_option(
        ctx, "metadata", parse_cli_args(metadata), scanjob.metadata
    )

    # log level
    scan_log_level = resolve_scan_option(
        ctx, "log_level", common.get("log_level", None), scanjob.log_level
    )

    # run scan (the project was already merged into `scanjob` above so CLI
    # resolution could honor CLI > job/project > env precedence)
    with _project_already_merged(scanjob):
        status = scan(
            scanners=scanjob,
            transcripts=tx,
            scans=scans,
            worklist=scan_worklist,
            validation=scan_validation,
            model=scan_model,
            model_config=scan_model_config,
            model_base_url=scan_model_base_url,
            model_args=scan_model_args,
            model_roles=scan_model_roles,
            max_transcripts=scan_max_transcripts,
            max_processes=scan_max_processes,
            limit=scan_limit,
            shuffle=scan_shuffle,
            results_buffer=scan_results_buffer,
            tags=scan_tags,
            metadata=scan_metadata,
            fail_on_error=common["fail_on_error"],
            log_level=scan_log_level,
            dry_run=dry_run,
        )

    # exit non-zero when the user asked us to fail on error and the scan
    # didn't complete cleanly
    if common["fail_on_error"] and not status.complete:
        ctx.exit(1)


def _looks_like_duration(value: str) -> bool:
    """Whether value is a number followed by one letter, such as 1h or 3d."""
    if not value[-1:].isalpha():
        return False
    try:
        int(value[:-1])
        return True
    except ValueError:
        return False


def _parse_comma_separated(value: str | None) -> list[str] | None:
    if value is not None:
        return value.split(",")
    else:
        return None


def _parse_validation(
    v: tuple[str, ...] | None,
) -> ValidationSet | dict[str, ValidationSet] | None:
    """Parse command line validation arguments into validation set(s).

    The following formats are valid for the CLI:

    -V deception.csv  this applies the deception.csv validation dataset to a single scanner (in this case the return value is ValidationSet)

    -V myscanner:deception.csv  this applies the deception.csv validation dataset to the scanner named 'myscanner' (in this case dict[str, ValidationSet] is returned)

    -V deception.csv:gt or myscanner:deception.csv:gt (in this case a predicate 'gt' is appended to the specification which will result in this predicate ending up in the validation set)

    Note that multiple -V CLI args can be passed (that's why the 'v' is a tuple), so the following is valid:

    -V myscanner:deception.csv -V yourscanner:thrift.csv

    Args:
        v: Tuple of validation specification strings from CLI.

    Returns:
        ValidationSet if single validation without scanner name,
        dict[str, ValidationSet] if multiple validations or with scanner names,
        None if no validations provided.

    Raises:
        click.UsageError: If the validation format is invalid.
    """
    if not v or len(v) == 0:
        return None

    # Parse each validation spec
    validation_dict: dict[str, ValidationSet] = {}
    single_validation: ValidationSet | None = None

    for spec in v:
        parts = spec.split(":")

        scanner_name: str | None = None
        file_path: str
        predicate: ValidationPredicate = "eq"

        if len(parts) == 1:
            # Format: file.csv
            file_path = parts[0]
        elif len(parts) == 2:
            # Format: scanner:file.csv OR file.csv:predicate
            # Check if the last part is a known predicate
            if parts[1] in PREDICATES:
                # file.csv:predicate
                file_path = parts[0]
                predicate = parts[1]  # type: ignore[assignment]
            else:
                # scanner:file.csv
                scanner_name = parts[0]
                file_path = parts[1]
        elif len(parts) == 3:
            # Format: scanner:file.csv:predicate
            scanner_name = parts[0]
            file_path = parts[1]
            if parts[2] not in PREDICATES:
                raise click.UsageError(
                    f"Unknown validation predicate '{parts[2]}'. Valid predicates: {', '.join(PREDICATES.keys())}"
                )
            predicate = parts[2]  # type: ignore[assignment]
        else:
            raise click.UsageError(
                f"Invalid validation format: '{spec}'. Expected format: [scanner:]file[:predicate]"
            )

        # Load the validation set
        try:
            vset = validation_set(file_path, predicate=predicate)
        except Exception as e:
            raise click.UsageError(
                f"Error loading validation file '{file_path}': {e}"
            ) from e

        # Store in appropriate structure
        if scanner_name:
            if scanner_name in validation_dict:
                raise click.UsageError(
                    f"Multiple validation sets specified for scanner '{scanner_name}'"
                )
            validation_dict[scanner_name] = vset
        else:
            if single_validation is not None:
                raise click.UsageError(
                    "Multiple validation sets without scanner names. Use format 'scanner:file.csv' to specify which scanner each validation applies to."
                )
            single_validation = vset

    # Decide what to return based on what we collected
    if validation_dict and single_validation:
        raise click.UsageError(
            "Cannot mix validation sets with and without scanner names. Either specify scanner names for all validations or for none."
        )
    elif validation_dict:
        return validation_dict
    elif single_validation:
        return single_validation
    else:
        return None


# the values are credentials, and the errors of the parsers quote their input
_NOT_SHOWN = "The value is not shown because it can hold credentials."


def extra_headers_from_option(
    ctx: click.Context, extra_headers: str | None
) -> dict[str, str] | None:
    try:
        return parse_extra_headers(extra_headers) if extra_headers else None
    except Exception:
        raise click.UsageError(
            "Could not read --extra-headers: pass a JSON or YAML mapping of header "
            f'names to text values, e.g. \'{{"X-Api-Key": "value"}}\'. {_NOT_SHOWN}',
            ctx,
        ) from None


T = TypeVar("T")


def resolve_scan_option(
    ctx: click.Context,
    option: str,
    option_value: T | None,
    scan_job_value: T | None,
) -> T | None:
    if ctx.get_parameter_source(option) == ParameterSource.ENVIRONMENT:
        _scan_environment_variable_warning(option)

    if scan_job_value is not None:
        if ctx.get_parameter_source(option) != ParameterSource.COMMANDLINE:
            return scan_job_value

    return option_value


def resolve_scan_option_multi(
    ctx: click.Context,
    options: list[str],
    option_value: T | None,
    scan_job_value: T | None,
) -> T | None:
    """Resolve option when value is derived from multiple CLI options."""
    if (
        len(options) > 0
        and ctx.get_parameter_source(options[0]) == ParameterSource.ENVIRONMENT
    ):
        _scan_environment_variable_warning(options[0])

    if scan_job_value is not None:
        if not any(
            ctx.get_parameter_source(opt) == ParameterSource.COMMANDLINE
            for opt in options
        ):
            return scan_job_value
    return option_value


def _scan_environment_variable_warning(option: str) -> None:
    env_var = f"SCOUT_SCAN_{option.upper()}"
    warn_once(
        logger,
        f"\nWARNING: Option '{option}' defined in environment variable {env_var}.\nUse of environment variables for global options is deprecated, please use scout project files instead:\nhttps://meridianlabs-ai.github.io/inspect_scout/projects.html\n",
    )
