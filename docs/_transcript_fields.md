Here are the available `Transcript` fields:

| Field | Type | Description |
|------------------------|------------------|------------------------|
| `transcript_id` | str | Globally unique identifier for a transcript (maps to `EvalSample.uuid` in Inspect logs). |
| `source_type` | str | Type of transcript source (e.g. "eval_log", "weave", etc.). |
| `source_id` | str | Globally unique identifier for a transcript source (maps to `eval_id` in Inspect logs) |
| `source_uri` | str | URI for source data (e.g. full path to the Inspect log file). |
| `date` | iso | Date/time when the transcript was created. |
| `task_set` | str | Set from which transcript task was drawn (e.g. Inspect task name or benchmark name) |
| `task_id` | str | Identifier for task (e.g. dataset sample id). |
| `task_repeat` | int | Repeat for a given task id within a task set (e.g. epoch). |
| `agent` | str | Agent used to to execute task. |
| `agent_args` | dict </br><small>JSON</small> | Arguments passed to create agent. |
| `model` | str | Main model used by agent. |
| `model_options` | dict </br><small>JSON</small> | Generation options for main model.  |
| `score` | JsonValue<br/><small>JSON</small> | Value indicating score on task. |
| `score_explanation` | str | Scorer's account of how it reached `score`, where it gave one. |
| `success` | bool |  Boolean reduction of `score` to succeeded/failed. |
| `message_count` | int | Total messages in conversation. |
| `total_time` | number | Time required to execute task (seconds) |
| `total_tokens` | number | Tokens spent in execution of task. |
| `error` | str | Error message that terminated the task. |
| `limit` | str | Limit that caused the task to exit (e.g. "tokens", "messages, etc.) |
| `trust_content` | bool | Whether the viewer may render the transcript's model output richly. `False` shows it as plain text. For Inspect logs this is the task's `ViewerConfig(trust_content=...)`. |
| `messages_from` | list\[str\] | `uuid`s of the `ModelEvent`s whose conversation `messages` is. Tool results that no later call's input has, such as those just before a compaction, come from `ToolEvent`s instead. Set by the transcript importers; `None` for Inspect logs. |
| `metadata` | dict\[str, JsonValue\] | Transcript source specific metadata (e.g. model, task name, errors, epoch, dataset sample id, limits, etc.). For Inspect logs this includes `sample_metadata`, `target` and `scores` from the sample body unless the scanner passes `metadata=False`. |
| `messages` | [list\[ChatMessage\]](https://inspect.aisi.org.uk/reference/inspect_ai.model.html#messages) | Message history. |
| `events` | [list\[Event\]](https://inspect.aisi.org.uk/reference/inspect_ai.event.html) | Event history (e.g. model events, tool events, etc.) |
| `timelines` | list\[Timeline\] | Optional list of custom timelines for this transcript. |

: {tbl-colwidths=\[20,30,50\]}

