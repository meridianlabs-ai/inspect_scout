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
| `input` | ScannerInput<br/><small>JSON</small> | Scanner input value (excluded by default). |
| `input_storage` | inline \| reference | Whether `input` is a self-contained copy or a reference to the source transcript (see [Referenced Input](#referenced-input)). |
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

By default (`record_input="copy"`, the default `scan()` option) each result row is a self-contained copy of the scanner's input. Passing `record_input="reference"` instead records a pointer back to the source transcript, which keeps result files small when scanning large transcripts:

``` python
status = scan(
    transcripts=transcripts_from("./logs"),
    scanners=[ctf_environment(), java_tool_calls()],
    record_input="reference",
)
```

Reference mode covers scanners whose input is a transcript. A reference holds the source transcript's location and id and the content filters, nothing more: it resolves to the transcript as the source stores it, without any change a scanner made to it in memory. A message, event or timeline input, and a transcript yielded by a custom `@loader` (which may change it), are recorded inline in either mode. Two kinds of row refer to the source transcript even so, and resolve to it rather than to anything a loader yielded. A transcript yielded by a custom `@loader` whose serialized form exceeds the parquet cell cap is recorded as a reference with full content, in either mode. And when a loader raises, the error row's input is the transcript being loaded, which reference mode records as a reference.

Whether a row is a copy or a reference is visible in the `input_storage` column, and the two other input columns are populated accordingly:

| Column | Inline row (`input_storage = "inline"`) | Reference row (`input_storage = "reference"`) |
|---|---|---|
| `input` | Serialized scanner input | NULL |
| `input_data` | Pools/attachments, or NULL | NULL |
| `input_content` | NULL | Content filters that reproduce the input, as one JSON string (e.g. `{"messages": "all", "events": ["model"], "timeline": null, "metadata": null}`), or NULL. The message, event and timeline filters are the scanner's own, except on the error row of a loader that raised, which holds filters that reproduce the read the loader was given (the one the scan shares among its scanners). `metadata` is `false` only when every scanner in the scan declined metadata: a transcript is read once for all scanners, so a scanner that declined it receives it when another wants it. |

A NULL `input_content` on a reference row means the filters weren't available when the row was recorded, and resolving the reference falls back to full content (`messages="all", events="all", timeline="all"`).

Even a `record_input="copy"` scan can produce reference rows: when a transcript's serialized input is too large to store inline, Scout degrades that row to a reference rather than failing the scan. It does the same when the transcript can't be read back for the record, with the failure as the row's error if the scanner raised none, unless the scan runs with `fail_on_error=True`, which raises the failure. Filter by `input_storage == "reference"` to find these rows regardless of the scan's `record_input` setting.

Use `resolve_input_reference()` to turn a reference row back into the `Transcript` the scanner saw. It re-reads the source named by `transcript_source_uri`, selects the sample by `transcript_id`, and applies the recorded `input_content` filters. It accepts any mapping of column name to value — for example a row of a data frame returned by `scan_results_df()`, or one from a record batch returned by `scan_results_arrow()`:

``` python
from inspect_scout import resolve_input_reference

transcript = resolve_input_reference(row)
```

In async code, use `resolve_input_reference_async()` from `inspect_scout.aio`.

A row that is not a reference raises a `ValueError`. A remote log is first copied whole to a local temporary directory, as a scan copies it, and the copy is removed when the process exits; set `SCOUT_DISABLE_REMOTE_FILE_CACHE=1` to read the log in place.

The row must include the `input_content` column, whether or not its value is NULL: a row without it (for example from a query that selects only some columns) raises a `ValueError` rather than resolving to full content. So does a value that is neither NULL nor the JSON string as stored (for example one already decoded into a mapping).

If the scan read a transcript database, `transcript_source_uri` is each transcript's original source (e.g. the `.eval` it was imported from) rather than the database. Pass the database location instead with `resolve_input_reference(row, transcripts="<database location>")`.

A location passed as `transcripts` can hold the row's `transcript_id` in more than one source: a retry of an eval set writes a new log that carries completed samples forward under their uuids. The source whose URI equals the row's `transcript_source_uri` is then the one read. If none does, `resolve_input_reference()` raises a `ValueError` that names the sources, so that you can pass a narrower location.

The Scout viewer (`scout view`) resolves reference rows when you open a result: it reads the sample that `transcript_source_uri`, `transcript_task_id` and `transcript_task_repeat` name, with your own credentials, checks that it is the row's `transcript_id`, and shows the input as it would show a copy. It reads `.eval` logs only: if the source is anything else (a JSON-format log, for example), has moved, can't be read or no longer holds that sample under that id and epoch, the input is not shown. A timeline that the log does not store is not sent: the viewer builds one from the events the row's filters kept. If the scan read a transcript database, the viewer reads each transcript's original source, not the database, so the input it shows is what the scanner received only where the database holds that source unchanged.

Result files written before these columns existed have no `input_storage` column at all; reading such a file, rows are treated as non-references.
