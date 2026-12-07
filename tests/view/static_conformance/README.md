# Static bundle conformance fixture

`fixture/` holds, for each transcript engine, a bundle's catalogs and what the live `scout view` API returns for a matrix of listing and distinct requests against them. The viewer's static API in ts-mono (`apps/scout/src/api/static-http`) is tested against a copy of it and must return the same results. After regenerating here, copy the fixture to ts-mono; nothing checks the two copies match.

- `eval-logs/`: the eval logs in `tests/recorder/logs` (SQLite transcript index) and a dozen hand-made scans (the scan store, also SQLite).
- `parquet/`: a parquet transcript database (DuckDB) of 60 transcripts with edge-case values: mixed-type scores, unicode, objects, nulls, and dates with different offsets.

Each engine directory contains:

- `api/`: the bundle's `manifest.json`, `config.json`, catalog shards and `columns.json`, without per-item files or `scanners.json`. Its paths are the bundler's placeholders (`/project`, `/transcripts`, `/scans`, `/home`).
- `cases.json.zst`: the requests. A listing case is `{"id", "kind": "transcripts" | "scans", "request": <POST body: filter, order_by, pagination>}`. Every listing case is paginated, as the viewer's grids are: without pagination the server skips the id tiebreaker (and sorts nothing when there's no `order_by`), so tied rows would come back in storage order, which follows the filesystem. A distinct case is `{"id", "kind", "distinct": {"column", "filter"}}`.
- `expected.json.zst`: results by case id. A listing case has `{"pages": [[id, ...], ...], "total_count"}`, following `next_cursor` from the first page until it is null. A distinct case has `{"values": [...]}`.

Requests the live API rejects (a non-200 response) are left out. The generator prints them.

## Regenerating

After a change to the bundler, the live query code or the case matrix:

```
.venv/bin/python -m tests.view.static_conformance.generate
```

Then copy `fixture/` to ts-mono. `test_static_conformance.py` rebuilds the catalogs and re-runs every tenth case against the live API, and fails when the committed fixture is out of date.
