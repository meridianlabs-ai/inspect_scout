### Data Frames {#data-frames}

```{=html}
<style type="text/css">
#data-frames td:nth-child(2) {
  font-size: 0.9em;
  line-height: 1.2;
}
#data-frames small {
  font-size: x-small;
}
</style>
```

The data frames available for each scanner contain information about the source evaluation and transcript, the results found for each transcript, as well as model calls, errors and other events which may have occurred during the scan.

#### Row Granularity

Note that by default the results data frame will include an individual row for each result returned by a scanner. This means that if a scanner returned [multiple results](custom_scanner.qmd#multiple-results) there would be multiple rows all sharing the same `transcript_id`. You can customize this behavior via the `rows` option of the scan results functions:

|  |  |
|------------------------------------|------------------------------------|
| `rows = "results"` | Default. Yield a row for each scanner result (potentially multiple rows per transcript) |
| `rows = "transcripts"` | Yield a row for each transcript (in which case multiple results will be packed into the `value` field as a JSON list of `Result`) and the `value_type` will be "resultset". |

: {tbl-colwidths=\[40,60\]}

#### Available Fields

The data frame includes the following fields (note that some fields include embedded JSON data, these are all noted below).

Note that the heavy JSON columns (`input` and `scan_events`) are excluded by default as they dominate file size and memory usage—pass `exclude_columns=[]` to include all columns, or an explicit list to exclude exactly those columns (the default exclusions are available as the `HEAVY_COLUMNS` constant, e.g. `exclude_columns=[*HEAVY_COLUMNS, "metadata"]`).

| Field | Type | Description |
|-------------------|-------------------|----------------------------------|
| `transcript_id` | str | Globally unique identifier for a transcript (e.g. sample `uuid` in the Inspect log). |
| `transcript_source_type` | str | Type of transcript source (e.g. "eval_log"). |
| `transcript_source_id` | str | Globally unique identifier for a transcript source (maps to `eval_id` in the Inspect log and analysis data frames). |
| `transcript_source_uri` | str | URI for source data (e.g. full path to the Inspect log file). |
| `transcript_date` | str | ISO 8601 datetime when the transcript was created. |
| `transcript_task_set` | str | Set from which transcript task was drawn (e.g. Inspect task name or benchmark name) |
| `transcript_task_id` | str | Identifier for task (e.g. dataset sample id). |
| `transcript_task_repeat` | int | Repeat for a given task id within a task set (e.g. epoch). |
| `transcript_agent` | str | Agent used to to execute task. |
| `transcript_agent_args` | dict </br><small>JSON</small> | Arguments passed to create agent. |
| `transcript_model` | str | Main model used by agent. |
| `transcript_model_options` | JsonValue<br/><small>JSON</small> | Generation options for main model. |
| `transcript_score` | JsonValue<br/><small>JSON</small> | Value indicating score on task. |
| `transcript_score_explanation` | str | Scorer's account of how it reached `score`, where it gave one. |
| `transcript_success` | bool |  Boolean reduction of `score` to succeeded/failed. |
| `transcript_message_count` | number | Total messages in conversation | 
| `transcript_total_time` | number | Time required to execute task (seconds) |
| `transcript_total_tokens` | number | Tokens spent in execution of task. |
| `transcript_error` | str | Error message that terminated the task. |
| `transcript_limit` | str | Limit that caused the task to exit (e.g. "tokens", "messages, etc.) |
| `transcript_trust_content` | bool | Whether the transcript's model output may be rendered richly (`False` shows it as plain text). |
| `transcript_metadata` | dict <br/><small>JSON</small> | Source specific metadata. |
| `scan_id` | str | Globally unique identifier for scan. |
| `scan_tags` | list\[str\]</br><small>JSON</small> | Tags associated with the scan. |
| `scan_metadata` | dict<br/><small>JSON</small> | Additional scan metadata. |
| `scan_git_origin` | str | Git origin for repo where scan was run from. |
| `scan_git_version` | str | Git version (based on tags) for repo where scan was run from. |
| `scan_git_commit` | str | Git commit for repo where scan was run from. |
| `scanner_key` | str | Unique key for scan within scan job (defaults to `scanner_name`). |
| `scanner_name` | str | Scanner name. |
| `scanner_version` | int | Scanner version. |
| `scanner_package_version` | int | Scanner package version. |
| `scanner_file` | str | Source file for scanner. |
| `scanner_params` | dict<br/><small>JSON</small> | Params used to create scanner. |
| `input_type` | transcript \| message \| messages \| event \| events | Input type received by scanner. |
| `input_ids` | list\[str\]<br/><small>JSON</small> | Unique ids of scanner input. |
| `input` | ScannerInput<br/><small>JSON</small> | Scanner input value (excluded by default). NULL when `input_storage` is `reference` or `unavailable`. |
| `input_storage` | inline \| reference \| unavailable | Whether `input` holds a copy of the scanner's input, the row refers to the source transcript instead, or the input is not recorded (see [Referenced Input](#referenced-input)). |
| `input_content` | str | The scanner's content filters, as a JSON string, when `input_storage` is `reference`; NULL otherwise (see [Referenced Input](#referenced-input)). |
| `uuid` | str | Globally unique id for scan result. |
| `label` | str | Label for the origin of the result (optional). |
| `value` | JsonValue<br/><small>JSON</small> | Value returned by scanner. |
| `value_type` | string \| boolean \| number \| array \| object \| null | Type of value returned by scanner. |
| `answer` | str | Answer extracted from scanner generation. |
| `explanation` | str | Explanation for scan result. |
| `metadata` | dict<br/><small>JSON</small> | Metadata for scan result. |
| `message_references` | list\[Reference\]<br/><small>JSON</small> | Messages referenced by scanner. |
| `event_references` | list\[Reference\]<br/><small>JSON</small> | Events referenced by scanner. |
| `validation_target` | JsonValue<br/><small>JSON</small> | Target value from validation set. |
| `validation_predicate` | str | Predicate used for comparison (e.g. "eq", "gt", etc.). |
| `validation_result` | JsonValue<br/><small>JSON</small> | Result returned from comparing `validation_target` to `value` using `validation_predicate`. |
| `validation_split` | str | Validation split the case was drawn from (if any). |
| `scan_error` | str | Error which occurred during scan. |
| `scan_error_traceback` | str | Traceback for error (if any) |
| `scan_error_type` | str | Error type (either "refusal" for refusals or null for other errors). |
| `scan_events` | list\[Event\]<br/><small>JSON</small> | Scan events (e.g. model event, log event, etc.) (excluded by default) |
| `scan_total_tokens` | number | Total tokens used by scan (only included when `rows = "transcripts"`). |
| `scan_model_usage` | dict \[str, ModelUsage\]<br/><small>JSON</small> | Token usage by model for scan (only included when `rows = "transcripts"`). |

: {tbl-colwidths=\[20,20,60\]}

#### Referenced Input

A result row holds a self-contained copy of the scanner's input, with two exceptions. The `input_storage` column says which kind a row is, and the other input columns are populated accordingly:

| Column | `inline` | `reference` | `unavailable` |
|---|---|---|---|
| `input` | Serialized scanner input | NULL | NULL |
| `input_content` | NULL | The scanner's content filters, as one JSON string (e.g. `{"messages": "all", "events": ["model"], "timeline": null, "metadata": null}`) | NULL |

A row is a `reference` when its input is a transcript whose serialized form is too large to store in a parquet cell: Scout records where to read it rather than failing the scan. It does the same when the transcript can't be read back for the record, with the failure as the row's error if the scanner raised none, unless the scan runs with `fail_on_error=True`, which stops the scan on that failure.

A scan can also record every transcript input that way, which keeps result files small when scanning large transcripts. Pass `record_input="reference"` to `scan()`:

``` python
status = scan(
    transcripts=transcripts_from("./logs"),
    scanners=[ctf_environment(), java_tool_calls()],
    record_input="reference",
)
```

Reference mode covers scanners whose input is a transcript. A message, event or timeline input, and a transcript yielded by a custom `@loader` (which may change it), are copied in either mode. When a loader raises, the error row's input is the transcript being loaded, which reference mode records as a reference.

A `record_input="reference"` scan also records `transcript_metadata` thinned, since a sample's metadata can be as large as its transcript: whitespace in strings is collapsed and long strings are shortened, and any other value over 1 KB as JSON is replaced with the string `Key removed from summary (> 1k)`. The key is retained. This is the thinning eval log summaries use, applied to the top-level values of `transcript_metadata`, so for an eval log the sample's own metadata (the `sample_metadata` value) is replaced as a whole once it exceeds 1 KB. The thinning applies to every row of the scan, including rows whose message or event input is recorded inline. Resolving a reference row returns the full metadata unless every scanner in the scan declined sample metadata; for those rows, and for `inline` and `unavailable` ones, read the sample from its source with `transcripts_from()`.

The input of a reference row is the transcript `transcript_id`, read with the filters in `input_content` from the source the scan read: the log at `transcript_source_uri` or, for a scan over a transcript database, that database (there `transcript_source_uri` is where the transcript first came from, and can be empty). It can be recovered for as long as the source holds that transcript, and as the source stores it, without any change a scanner made to it in memory. The message, event and timeline filters are the scanner's own. `metadata` is `false` only when every scanner in the scan declined metadata: a transcript is read once for all scanners, so a scanner that declined it receives it when another wants it.

`resolve_input_reference()` reads it back. It accepts any mapping of column name to value — for example a row of a data frame returned by `scan_results_df()`, or one from a record batch returned by `scan_results_arrow()`:

``` python
from inspect_scout import resolve_input_reference

transcript = resolve_input_reference(row)
```

In async code, use `resolve_input_reference_async()` from `inspect_scout.aio`. Neither function imposes a size limit by default. Pass `max_bytes` to set a source limit. A row that is not a reference raises a `ValueError`. For a remote `.eval` file, passing `max_bytes` makes Scout read the relevant ranges in place. By default, Scout copies the entire remote log to a temporary directory and removes the copy when the process exits. Set `SCOUT_DISABLE_REMOTE_FILE_CACHE=1` to read in place even without a size limit.

If the scan read a transcript database, `transcript_source_uri` is each transcript's original source (e.g. the `.eval` it was imported from) rather than the database. Pass the database location instead with `resolve_input_reference(row, transcripts="<database location>")`.

When you open a result in `scout view`, Scout uses the scanner's filters to read the input from the recorded `.eval` log or from the transcript database named in the scan. Only open trusted scans this way. Scout reads these locations with the viewer server's filesystem credentials.

The standalone viewer checks the 8 MiB limit **before** applying the scanner's filters. It checks the whole uncompressed sample in an `.eval` log or the transcript's stored content in a database. For example, a messages-only scanner cannot show the input from a 40 MiB sample even if the messages alone would fit.

For a remote `.eval` log, the standalone viewer reads the sample index, ZIP directory and requested sample using range reads. The limit covers the sample. Reading the index and ZIP directory can transfer additional data. For transcript databases, a slow query can still delay other viewer requests.

A test sample containing many short messages used about 235 MiB of additional memory at that limit. Actual memory use depends on the content, including how much data is shared between events. If the source is missing, too large or unsupported (including a JSON log), the result stays visible with an explanation in place of the input.

An embedded viewer only resolves references when its host supplies a resolver. Offline bundles include the result and an explanation for reference rows. They never read or include the referenced input.

A row is `unavailable` when the transcript that is too large was yielded by a custom `@loader`. The loader may have changed it, so the source would not reproduce it, and the row records no input.

Result files written before these columns existed have neither of them. When a scan started then is resumed, a scanner's result file that gains rows has NULL in both for its earlier rows, and one that gains none stays without them. A row with no `input_storage` is a copy.
