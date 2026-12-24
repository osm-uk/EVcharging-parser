# EV charging location importer

This project downloads electric-vehicle charging locations from Open Charge
Point Interface (OCPI) feeds, converts them into GeoJSON with OpenStreetMap
(OSM) tags, compares those features with OSM, and uploads features needing
review to Supabase. It is intended to help keep UK charging-station data in OSM
up to date and to supply review tasks to the associated website. CPO means
charge point operator.

## What the importer does

Each active parser follows the same broad flow:

1. Fetch locations from the CPO's OCPI endpoint. Shell responses are paginated;
   the shared code checks for missing or duplicate location IDs.
2. Convert published locations and their active connector details to GeoJSON.
   The parsers map source-specific brand, operator, and reference information
   to OSM tags. Shell and GeniePoint omit sites below 50 kW.
3. Query Overpass for UK charging stations for the relevant operators. The
   importer keeps a feature in the review set if it cannot find an OSM element
   with the same OCPI location reference and all of the generated tags.
4. Write raw OCPI JSON, parsed GeoJSON, and review GeoJSON files.
5. Upload review features to the Supabase `station_tasks` table, using the
   snapshot's UTC `source_vintage`.

The shared implementation is in `ocpi_common.py`; it handles fetching,
validation, GeoJSON creation, Overpass retries, comparison, file cleanup, and
Supabase uploads. Overpass requests try `overpass-api.de`, `overpass.ch`, and
`overpass.private.coffee`. The `overpass.ch` mirror is skipped unless
`OVERPASS_CH_API_KEY` is configured.

## Parsers

| Script | Source | Credential | Current behavior |
|---|---|---|---|
| `parse_gridserve.py` | Gridserve OCPI | `GRIDSERVE_API_KEY` | Writes all three output types, compares with OSM, uploads review features, and cleans up old outputs. |
| `parse_shell.py` | Shell Recharge OCPI, including the Ubitricity operator in that feed | `SHELL_API_KEY` | Fetches paginated data, writes all three output types, compares with OSM, uploads review features, and cleans up old outputs. |
| `parse_geniepoint.py` | GeniePoint public locations feed | None for the source feed | Writes all three output types and uploads review features. Its cleanup call currently removes old raw JSON only. |
| `parse_motorfuelgroup.py` | Motor Fuel Group public locations feed | None | Writes raw JSON, tagged GeoJSON, and review GeoJSON; uploads review features to Supabase with the feed snapshot's UTC vintage. |

`parse_communityshell.py` and `parse_ubitricity.py` are inactive; their source
feeds are no longer handled separately.

## Generated files and cleanup

The parsers write files in the current working directory:

- `<host>-YYYYMMDD.json` — raw locations returned by the source.
- `<host>-YYYYMMDD.geojson` — parsed OSM-tagged features.
- `<host>-review-YYYYMMDD.geojson` — parsed features that need OSM review.

The shared cleanup routine only considers files matching the selected host's
dated output-name patterns. For output types enabled by the caller, it retains
the two newest files and preserves JSON/GeoJSON associated with an inspection
date. It does not delete unrelated files. Gridserve and Shell enable cleanup
for all their output types; GeniePoint currently enables cleanup for raw JSON
only. The generated JSON, GeoJSON, and inspection reports remain available in
the local working directory unless removed by that cleanup routine.

GitHub Actions runs in a temporary checkout. Files written or deleted there
are not committed to the repository and do not persist after the job unless
the workflow is extended to upload them as artifacts or commit them.

## Local setup

Python 3.12 is the version used by the GitHub Actions workflow. Install the
project's third-party dependency with:

```sh
python -m pip install -r requirements.txt
```

`requirements.txt` lists `requests`; the other imports are from Python's
standard library.

For local credentials, copy `.env.example` to
`~/.config/evcharging/.env` and fill in the values you need. By default, the
parsers read credentials from environment variables or that file. Set
`EVCHARGING_ENV_FILE` if you want to use a different file.

Relevant variables:

| Variable | Required for | Notes |
|---|---|---|
| `GRIDSERVE_API_KEY` | Gridserve parser | Gridserve feed credential. |
| `SHELL_API_KEY` | Shell parser | Shell feed credential. |
| `SUPABASE_URL` | Uploading review features | Supabase project URL. |
| `SUPABASE_SERVICE_ROLE_KEY` | Uploading review features | Keep this secret; it grants trusted importer access. |
| `OVERPASS_CH_API_KEY` | Optional | Enables the `overpass.ch` mirror; other Overpass endpoints are still tried without it. |

GeniePoint does not require an API key to fetch its source feed, but its
current parser uploads review features and therefore needs the Supabase
credentials when there are features to upload.

Run an individual parser with:

```sh
python parse_gridserve.py
python parse_shell.py
python parse_geniepoint.py
python parse_motorfuelgroup.py
```

### Inspecting a downloaded feed

`inspect_locations.py` reports data-quality details such as publication
status, missing or suspicious fields, and connector-power values. It reads a
downloaded locations JSON file, prints a report to the terminal, and writes a
text report alongside the input as `<input-name>-inspection.txt`. Use
`--format json` to print machine-readable output; the text report is still
saved:

```sh
python inspect_locations.py my-locations.json
python inspect_locations.py my-locations.json --format json
```

Replace `my-locations.json` with the path to a downloaded source JSON file.

### Tests

Run the unit tests with:

```sh
python -m unittest -v
```

The tests cover parser mappings, shared conversion and validation behavior,
Overpass fallback/retries, output cleanup, and the Supabase upload path.

## Repository hygiene

`.gitignore` keeps local credential files, Python bytecode and virtual
environments, and editor settings out of commits. It also ignores files
matching `*.json`, `*.geojson`, and `*-inspection.txt`, which covers the
downloaded data, parsed outputs, and inspection reports. The JSON and GeoJSON
patterns are broad: they ignore every file with those extensions anywhere in
the repository, including any future JSON configuration or data files.
`.env.example` is explicitly kept trackable as a safe template.

Ignoring a file does not delete it from disk or stop Git from tracking it if it
was already committed. If generated data files have already been committed,
remove them from Git's index separately; the local files can remain in place.

## GitHub Actions

The workflow at `.github/workflows/automate.yml`:

- Runs Gridserve on Sundays at 03:41 UTC and Shell on Wednesdays at 03:41 UTC.
- Runs Motor Fuel Group on Mondays and GeniePoint on Tuesdays, also at 03:41
  UTC.
- Supports manual runs for `gridserve`, `motorfuelgroup`, `geniepoint`,
  `shell`, or `all`.
- Sets up Python 3.12 and installs dependencies from `requirements.txt`.
- Passes credentials to the parser through environment variables backed by
  GitHub Actions repository secrets.

Add these repository secrets for scheduled or manual runs:

- `GRIDSERVE_API_KEY`
- `SHELL_API_KEY`
- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY`
- `OVERPASS_CH_API_KEY` (optional)

The cron expressions are in `.github/workflows/automate.yml`. Motor Fuel Group
and GeniePoint use the Supabase and Overpass secrets listed above; neither
requires a CPO API key. Successful review-enabled runs print a summary with
fetched locations, GeoJSON features, review features, uploaded Supabase rows,
and the source snapshot's UTC vintage. A failed upload raises an error and
fails the workflow step instead of printing a success summary.

## Supabase

The importer sends review features to the `station_tasks` table with the
source host, OCPI location reference, source vintage, and GeoJSON feature.
Database setup, constraints, and the website's task-claiming model are
documented in [`SUPABASE_DATABASE_SCHEMA.md`](./SUPABASE_DATABASE_SCHEMA.md).
The canonical setup script, `supabase/station_task_rpcs.sql`, is in the
EVcharging web-app project and creates/updates the table, security settings,
and RPCs in one run; it is not included in this importer repository.
Never commit local credentials or expose the Supabase service-role key.

On a successful run with a fully fetched, validated, non-empty source snapshot,
the importer uploads that snapshot's review features and then deletes older
rows for the same `ocpi_host` when their status is `pending`, `superseded`, or
`claimed` with a claim older than 24 hours. Active claims and completed history
are retained. The deletion is restricted to rows whose `source_vintage` is
older than the snapshot just uploaded. A failed upload prevents cleanup. If
the non-empty snapshot produces no review features, the importer skips the
empty insert but still cleans up eligible old rows. An empty source snapshot
never triggers either upload or cleanup.
For paginated feeds, the importer checks that the combined page count matches
the API's reported total before treating the fetch as complete.

Supabase POST uploads are not retried automatically: a timeout can leave the
client unsure whether the insert committed, and retrying the same vintage may
conflict with the unique constraint. The cleanup DELETE is idempotent and is
retried up to three times for network errors, HTTP 429, and transient server
errors. If cleanup still fails, the parser reports an error; successfully
inserted rows remain, and the next successful snapshot can retry cleanup.
