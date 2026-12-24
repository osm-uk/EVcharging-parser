# Supabase station-task database

## What this database is for

The website will use Supabase to distribute EV-charging features that still
need OSM work among signed-in mappers. The source feature is stored as GeoJSON
in `feature`; `ocpi_host` and `location_ref` identify the source location
independently of its operator tags.

Each row represents one version of a feature from an OCPI source snapshot.
The importer adds rows for each new source vintage. A fixed `source_vintage`
identifies that snapshot, so there is no separate `imported_at` or
`import_batch_id` column. The importer must use the same vintage for every row
from one snapshot and a different vintage for a later snapshot.

Claim state is stored on the version row. The website offers only the newest
`source_vintage` for a source host. A claim expires after 24 hours, and the
database prevents two active leases for the same `ocpi_host` and
`location_ref`. A newer version may be imported while an older version is
leased; the active old lease is retained so the mapper can finish it, but an
old released or expired version must not become claimable again. Completing a
version supersedes older pending versions for that location.

`osm_element_type`, `osm_element_id`, and `osm_changeset_id` record the OSM
object and changeset associated with completion. The OSM element ID is
meaningful together with its type, since OSM has separate node, way, and
relation ID spaces.

## Columns

| Column | Type | Required? | Default | Allowed values / constraints | Why it exists |
|---|---|---:|---|---|---|
| `id` | `bigint` | Yes | Generated identity | Unique primary key. | Identifies this particular imported feature version and is used by the app when claiming or completing it. |
| `source_vintage` | `timestamptz` | Yes | None | A timestamp supplied by the importer. Unique with `ocpi_host` and `location_ref`. | Identifies when/version of the OCPI snapshot represented by this row; it is not the time Supabase received the row. |
| `ocpi_host` | `text` | Yes | None | Non-empty text. | Identifies the OCPI source/feed. This is distinct from the feature's `operator` tag. |
| `location_ref` | `text` | Yes | None | Non-empty text. | Stable source identity from `ref:ocpi:location`. |
| `feature` | `jsonb` | Yes | None | Must be a JSON object whose `type` is `Feature`. | Preserves the full source GeoJSON feature, including properties and geometry. |
| `status` | `text` | Yes | `'pending'` | `pending`, `claimed`, `complete_app`, `complete_outside_app`, or `superseded`. | Tracks the work state for this source version. |
| `claimed_by` | `uuid` | No | `NULL` | Must be set while status is `claimed`; otherwise it must be `NULL`. | Identifies the signed-in mapper holding the lease. |
| `claim_token` | `uuid` | No | `NULL` | Must be set while status is `claimed`; otherwise it must be `NULL`. | Proves ownership of this particular claim when renewing, releasing, or completing it. |
| `claimed_at` | `timestamptz` | No | `NULL` | Must be set while status is `claimed`; otherwise it must be `NULL`. | Starts the fixed-duration lease. Expiry is derived from this timestamp by the claim function. |
| `completed_by` | `uuid` | No | `NULL` | Required for either completion status; otherwise `NULL`. | Records which signed-in mapper completed the task. |
| `completed_at` | `timestamptz` | No | `NULL` | Required for either completion status; otherwise `NULL`. | Records when the task was completed. |
| `osm_element_type` | `text` | No | `NULL` | `node`, `way`, or `relation`. Must be present together with `osm_element_id`; required on completion. | Identifies the OSM object that was matched or edited. |
| `osm_element_id` | `bigint` | No | `NULL` | Positive integer. Must be present together with `osm_element_type`; required on completion. | Identifies the OSM object within its element type. |
| `osm_changeset_id` | `bigint` | No | `NULL` | Positive integer when present; required for `complete_app`. | Records the changeset used for an in-app upload. It may also be recorded for an outside-app completion when known. |

## Database setup

The canonical setup script is `supabase/station_task_rpcs.sql` in the
EVcharging web-app project. Run that single script in the Supabase SQL Editor
for a new database or to bring an existing database up to date. It creates the
table and indexes if missing, enables row-level security, applies grants, and
creates or replaces the RPC functions. This importer repository documents the
schema but does not contain that setup script.

The SQL below is retained as a table-definition reference; do not run it
separately instead of the canonical setup script. The table has row-level
security enabled and no direct access policies for `anon` or
`authenticated`. The website should access it through carefully checked RPC
functions rather than direct table queries. The trusted importer can use the
service-role key; never put that key in the static website.

```sql
create table public.station_tasks (
  id bigint generated by default as identity primary key,
  source_vintage timestamptz not null,
  ocpi_host text not null,
  location_ref text not null,
  feature jsonb not null,

  status text not null default 'pending'
    check (status in (
      'pending',
      'claimed',
      'complete_app',
      'complete_outside_app',
      'superseded'
    )),

  claimed_by uuid,
  claim_token uuid,
  claimed_at timestamptz,

  completed_by uuid,
  completed_at timestamptz,

  osm_element_type text,
  osm_element_id bigint,
  osm_changeset_id bigint,

  constraint station_tasks_ocpi_host_nonempty
    check (btrim(ocpi_host) <> ''),

  constraint station_tasks_location_ref_nonempty
    check (btrim(location_ref) <> ''),

  constraint station_tasks_feature_is_geojson_feature
    check (
      jsonb_typeof(feature) = 'object'
      and feature->>'type' = 'Feature'
    ),

  constraint station_tasks_one_version_per_vintage
    unique (ocpi_host, location_ref, source_vintage),

  constraint station_tasks_claim_fields_consistent
    check (
      (
        status = 'claimed'
        and claimed_by is not null
        and claim_token is not null
        and claimed_at is not null
      )
      or
      (
        status <> 'claimed'
        and claimed_by is null
        and claim_token is null
        and claimed_at is null
      )
    ),

  constraint station_tasks_completion_fields_consistent
    check (
      (
        status in ('complete_app', 'complete_outside_app')
        and completed_by is not null
        and completed_at is not null
      )
      or
      (
        status not in ('complete_app', 'complete_outside_app')
        and completed_by is null
        and completed_at is null
      )
    ),

  constraint station_tasks_osm_element_type_valid
    check (
      osm_element_type is null
      or osm_element_type in ('node', 'way', 'relation')
    ),

  constraint station_tasks_osm_element_pair
    check (
      (osm_element_type is null and osm_element_id is null)
      or
      (osm_element_type is not null and osm_element_id is not null)
    ),

  constraint station_tasks_osm_element_id_positive
    check (osm_element_id is null or osm_element_id > 0),

  constraint station_tasks_osm_changeset_id_positive
    check (osm_changeset_id is null or osm_changeset_id > 0),

  constraint station_tasks_completion_has_osm_element
    check (
      status not in ('complete_app', 'complete_outside_app')
      or (osm_element_type is not null and osm_element_id is not null)
    ),

  constraint station_tasks_app_completion_has_changeset
    check (status <> 'complete_app' or osm_changeset_id is not null)
);

create index station_tasks_location_vintage_idx
  on public.station_tasks (ocpi_host, location_ref, source_vintage desc);

create index station_tasks_claimed_at_idx
  on public.station_tasks (claimed_at)
  where status = 'claimed';

create unique index station_tasks_one_active_lease_per_location
  on public.station_tasks (ocpi_host, location_ref)
  where status = 'claimed';

alter table public.station_tasks enable row level security;

revoke all on table public.station_tasks from anon, authenticated;
grant all on table public.station_tasks to service_role;
grant usage, select on sequence public.station_tasks_id_seq to service_role;
```

## Website access and RPCs

Keep row-level security enabled with no direct `anon` or `authenticated`
table policies. The website must call authenticated RPC functions instead of
querying or updating the table directly. These functions should be
`SECURITY DEFINER`, check `auth.uid()`, and be executable only by
authenticated users. The trusted importer may use the service-role key; never
expose it to the browser.

The canonical setup script in the web-app project defines these RPCs:

- `list_station_task_sources()` returns distinct `ocpi_host` values for the
  source selector.
- `claim_next_station_task(p_ocpi_host, p_exclude_task_ids)` resets expired
  claims and returns a pending version only from the maximum `source_vintage`
  for the selected `ocpi_host`, with its claim token. Excluded task IDs prevent
  locations skipped in the current queue session from immediately reappearing.
- `release_station_task(p_task_id, p_claim_token)` returns a user's claimed
  task to pending when the claim token matches.
- `complete_station_task(...)` validates the active claim and records either
  `complete_app` or `complete_outside_app`, including OSM element details. It
  also supersedes older pending versions.

The RPCs do not independently compare OSM tags. Before recording
`complete_outside_app`, the website must verify that the managed tags match.
An app completion requires an OSM changeset ID as well as the OSM element
type and ID.

## Website environment selection

The website's Dev/Live endpoints and browser-safe Supabase publishable keys
are configured in `js/app-config.js`. Dev uses the OSM Dev API and the dev
Supabase project; Live uses production OSM and the production Supabase
project. The website requests the upstream OSM `provider_token` from the
selected Supabase OIDC session. OAuth client secrets remain in the
corresponding Supabase Auth provider settings and must not be included in
website code.

The current Live environment permits sign-in but disables OSM task access and
editing while the development workflow is tested. Dev loads tasks from
`station_tasks`, releases skipped or exited claims, records app/outside-app
completion, and loads the next task. Each task's source GeoJSON feature is in
the `feature` column.

## Operational notes

- The importer supplies `source_vintage`; there is deliberately no database
  default that could accidentally substitute the import time.
- The Python parsers can upload review features when
  `include_supabase_upload=True` is set alongside `include_review=True`. Upload
  is disabled by default and happens only after the Overpass comparison and
  review GeoJSON write succeed.
- Configure local parser credentials in `~/.config/evcharging/.env`; see
  `.env.example` for the variable names. The parsers also honor environment
  variables directly, so GitHub Actions can map repository secrets to
  `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`. Never commit `.env` or expose
  the service-role key.
- Overpass requests try `overpass-api.de`, `overpass.ch`, then
  `overpass.private.coffee`, with up to five cycles and exponential backoff.
  Configure `OVERPASS_CH_API_KEY` to enable the `overpass.ch` mirror; without
  it, that mirror is skipped.
- The parser captures one UTC `source_vintage` after all OCPI response pages
  have been fetched successfully and uses it for every uploaded feature in
  that run. Paginated responses are checked against the API's reported total
  before the snapshot is considered complete.
- Each non-empty review snapshot is sent in one batch POST, rather than
  inserting its rows one at a time. The claim RPC offers only the maximum
  stored `source_vintage` for each host, so that vintage represents the
  snapshot currently being served.
- After a complete, validated, non-empty snapshot's review rows are uploaded
  successfully, the importer deletes older rows for that `ocpi_host` whose
  status is `pending` or `superseded`, or whose status is `claimed` with
  `claimed_at` more than 24 hours old. Active claims and completed history are
  retained. The deletion is limited to `source_vintage` values older than the
  uploaded snapshot. If the source snapshot is empty, the importer skips both
  upload and cleanup. If a non-empty snapshot has no review features, it skips
  the empty insert but still cleans up eligible older rows.
- Upload and cleanup are separate REST requests, not one database
  transaction. Cleanup is never attempted unless the upload succeeds (or the
  complete snapshot has no review rows to insert). If upload fails, no rows
  are deleted. If cleanup fails after a successful upload, the parser fails
  visibly and leaves the newly uploaded rows in place. POST uploads are not
  retried automatically because a timeout may occur after the database
  committed the insert; idempotent cleanup DELETE requests are retried up to
  three times for network errors, HTTP 429, and transient server errors.
- If an OCPI source does not provide a vintage, assign one when the GeoJSON
  snapshot is created and keep it consistent across that snapshot. Use a new
  vintage when the source snapshot changes.
- On a repeated import of the exact same vintage, the unique constraint
  prevents duplicate rows. The importer should treat that as a retry or handle
  the conflict deliberately.
- The partial unique index allows only one row per logical location to have
  `status = 'claimed'`. Expired claims still occupy that slot until an RPC
  clears or resets them.
- The claim RPC must clear or reset expired claims before claiming another
  version; the lease duration is 24 hours.
- An outside-app completion stores the matched OSM element type and ID, and
  the website must compare the feature's managed tags with OSM before calling
  the completion RPC.
