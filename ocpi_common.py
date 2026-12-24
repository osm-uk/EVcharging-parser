import json
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from textwrap import dedent
from urllib.parse import quote

import requests


OSM_SOCKET_TYPES = {
    "IEC_62196_T2_COMBO_CABLE_DC": "type2_combo",
    "CHADEMO_CABLE_DC": "chademo",
    "IEC_62196_T2_SOCKET_AC": "type2",
    "IEC_62196_T2_CABLE_AC": "type2_cable",
}
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_CH_URL = "https://api.overpass.ch/v1/{api_key}/interpreter"
OVERPASS_PRIVATE_COFFEE_URL = (
    "https://overpass.private.coffee/api/interpreter"
)
OVERPASS_RETRY_CYCLES = 5
OVERPASS_INITIAL_BACKOFF_SECONDS = 10
OCPI_REQUEST_TIMEOUT = (10, 120)
SUPABASE_DELETE_MAX_ATTEMPTS = 3
SUPABASE_DELETE_INITIAL_BACKOFF_SECONDS = 2


def fetch_uk_osm_charging_stations(osm_operator):
    """Fetch UK charging-station elements with an OCPI location ref and operator."""
    query = dedent(f"""
    [out:json][timeout:25];
    nwr["ref:ocpi:location"]["operator"={json.dumps(osm_operator, ensure_ascii=False)}]
       ["amenity"="charging_station"](49.8,-8.7,60.9,1.8);
    out center tags;
    """)
    load_env_file()
    api_key = os.environ.get("OVERPASS_CH_API_KEY", "").strip()
    endpoints = [("overpass-api.de", OVERPASS_URL)]
    if api_key:
        endpoints.append(
            (
                "overpass.ch",
                OVERPASS_CH_URL.format(api_key=quote(api_key, safe="")),
            )
        )
    else:
        logging.warning(
            "Skipping overpass.ch because OVERPASS_CH_API_KEY is not configured"
        )
    endpoints.append(("overpass.private.coffee", OVERPASS_PRIVATE_COFFEE_URL))

    unavailable_endpoints = set()
    failures = []
    backoff_seconds = OVERPASS_INITIAL_BACKOFF_SECONDS
    cycles_attempted = 0
    for cycle in range(OVERPASS_RETRY_CYCLES):
        cycles_attempted = cycle + 1
        retry_after_seconds = 0
        for server, url in endpoints:
            if server in unavailable_endpoints:
                continue
            try:
                response = requests.post(
                    url,
                    data={"data": query},
                    headers={
                        "Accept": "application/json",
                        "Content-Type": (
                            "application/x-www-form-urlencoded;charset=UTF-8"
                        ),
                        "User-Agent": "EVcharging-OCPI-parser/1.0",
                    },
                    timeout=180,
                )
            except requests.RequestException as error:
                failure = type(error).__name__
                failures.append(f"{server}: {failure}")
                logging.warning(
                    "Overpass request to %s failed (%s)", server, failure
                )
                continue

            if response.status_code in (429, 500, 502, 503, 504):
                if server == "overpass.ch" and response.status_code == 429:
                    try:
                        error_data = response.json()
                    except ValueError:
                        error_data = {}
                    if (
                        isinstance(error_data, dict)
                        and error_data.get("error") == "quota_exceeded"
                    ):
                        unavailable_endpoints.add(server)
                        failures.append(f"{server}: quota_exceeded")
                        logging.warning(
                            "overpass.ch quota exceeded; skipping it for this run"
                        )
                        continue

                retry_after = _retry_after_seconds(response.headers)
                retry_after_seconds = max(retry_after_seconds, retry_after)
                failures.append(f"{server}: HTTP {response.status_code}")
                logging.warning(
                    "Overpass %s returned HTTP %s",
                    server,
                    response.status_code,
                )
                continue

            if server == "overpass.ch" and response.status_code in (401, 403):
                unavailable_endpoints.add(server)
                failures.append(f"{server}: HTTP {response.status_code}")
                logging.warning(
                    "overpass.ch rejected its API key (HTTP %s); skipping it",
                    response.status_code,
                )
                continue

            if response.status_code == 400:
                raise RuntimeError(
                    f"Overpass {server} rejected the query (HTTP 400)"
                )
            if response.status_code >= 400:
                unavailable_endpoints.add(server)
                failures.append(f"{server}: HTTP {response.status_code}")
                logging.warning(
                    "Overpass %s returned HTTP %s; skipping it for this run",
                    server,
                    response.status_code,
                )
                continue

            try:
                data = response.json()
            except ValueError:
                failures.append(f"{server}: invalid JSON response")
                logging.warning("Overpass %s returned invalid JSON", server)
                continue

            if not isinstance(data, dict):
                failures.append(f"{server}: invalid response shape")
                logging.warning("Overpass %s returned an invalid response", server)
                continue
            if data.get("remark"):
                remark = str(data["remark"])
                failures.append(f"{server}: {remark}")
                logging.warning("Overpass %s reported: %s", server, remark)
                continue
            if not isinstance(data.get("elements"), list):
                failures.append(f"{server}: missing elements")
                logging.warning("Overpass %s response has no elements list", server)
                continue
            logging.info("Overpass query succeeded via %s", server)
            return data

        if len(unavailable_endpoints) == len(endpoints):
            break
        if cycle + 1 < OVERPASS_RETRY_CYCLES:
            delay = max(backoff_seconds, retry_after_seconds)
            logging.warning(
                "All available Overpass mirrors failed; retry cycle %s/%s "
                "in %s seconds",
                cycle + 1,
                OVERPASS_RETRY_CYCLES,
                delay,
            )
            time.sleep(delay)
            backoff_seconds *= 2

    failure_details = "; ".join(failures)
    raise RuntimeError(
        f"All available Overpass mirrors failed after "
        f"{cycles_attempted} cycles: {failure_details}"
    )


def _retry_after_seconds(headers):
    """Return a numeric Retry-After delay, or zero when absent or invalid."""
    try:
        return max(0, int(headers.get("Retry-After", 0)))
    except (TypeError, ValueError):
        return 0


def compare_with_osm(ocpi_geojson, osm_data):
    """Keep parsed features without a matching OSM element containing every tag."""
    elements_by_location_ref = {}
    for element in osm_data["elements"]:
        tags = element.get("tags", {})
        location_ref = tags.get("ref:ocpi:location")
        if location_ref is not None:
            elements_by_location_ref.setdefault(str(location_ref), []).append(element)

    review_features = []
    for feature in ocpi_geojson["features"]:
        properties = feature["properties"]
        location_ref = properties.get("ref:ocpi:location")
        matches = (
            elements_by_location_ref.get(str(location_ref), [])
            if location_ref is not None
            else []
        )

        if any(
            all(
                value is not None and element.get("tags", {}).get(key) == str(value)
                for key, value in properties.items()
            )
            for element in matches
        ):
            continue

        review_features.append(feature)

    return feature_collection(review_features)


def write_ocpi_host_outputs(
    ocpi_host,
    locations,
    full_geojson,
    date,
    *,
    include_full_geojson=True,
    include_review=True,
    include_supabase_upload=False,
    source_vintage=None,
):
    """Save raw and parsed data, optionally comparing it against OSM."""
    filenames = []
    locations_filename = f"{ocpi_host}-{date}.json"
    write_json(locations, locations_filename)
    filenames.append(locations_filename)

    if not include_full_geojson:
        return filenames

    full_filename = f"{ocpi_host}-{date}.geojson"
    write_json(full_geojson, full_filename)
    filenames.append(full_filename)

    if not include_review:
        return filenames

    operators = set()
    for index, feature in enumerate(full_geojson["features"]):
        properties = feature.get("properties", {})
        osm_operator = properties.get("operator")
        if not isinstance(osm_operator, str) or not osm_operator.strip():
            raise ValueError(
                f"Feature {index} has no non-empty operator tag for OSM matching"
            )
        operators.add(osm_operator)

    osm_data = {"elements": []}
    for osm_operator in sorted(operators):
        osm_data["elements"].extend(
            fetch_uk_osm_charging_stations(osm_operator)["elements"]
        )
    review_geojson = compare_with_osm(full_geojson, osm_data)
    review_filename = f"{ocpi_host}-review-{date}.geojson"
    write_json(review_geojson, review_filename)
    filenames.append(review_filename)

    uploaded_rows = None
    deleted_rows = None
    if include_supabase_upload:
        if not locations:
            logging.warning(
                "%s source snapshot is empty; skipping Supabase upload and cleanup",
                ocpi_host,
            )
        else:
            uploaded_rows = upload_review_features_to_supabase(
                ocpi_host,
                review_geojson,
                source_vintage,
            )
            deleted_rows = delete_old_station_tasks(
                ocpi_host,
                source_vintage,
            )

    if uploaded_rows is not None:
        source_vintage_text = (
            source_vintage.isoformat()
            if isinstance(source_vintage, datetime)
            else str(source_vintage)
        )
        print(
            f"Run summary ({ocpi_host}): "
            f"fetched_locations={len(locations)}, "
            f"geojson_features={len(full_geojson['features'])}, "
            f"review_features={len(review_geojson['features'])}, "
            f"supabase_rows_uploaded={uploaded_rows}, "
            f"supabase_old_rows_deleted="
            f"{deleted_rows if deleted_rows is not None else 'count unavailable'}, "
            f"source_vintage={source_vintage_text}"
        )

    return filenames


def cleanup_ocpi_host_outputs(
    ocpi_host,
    directory=".",
    *,
    include_full_geojson=True,
    include_review=True,
):
    """Remove old generated outputs while preserving inspection and recent files."""
    output_dir = Path(directory)
    host_prefix = re.escape(ocpi_host)
    output_patterns = {"json": re.compile(rf"^{host_prefix}-(\d{{8}})\.json$")}
    if include_full_geojson:
        output_patterns["geojson"] = re.compile(
            rf"^{host_prefix}-(\d{{8}})\.geojson$"
        )
    if include_review:
        output_patterns["review"] = re.compile(
            rf"^{host_prefix}-review-(\d{{8}})\.geojson$"
        )
    inspection_pattern = re.compile(
        rf"^{host_prefix}-(\d{{8}})-inspection\.txt$"
    )

    files_by_type = {file_type: [] for file_type in output_patterns}
    inspection_dates = set()
    for path in output_dir.iterdir():
        if not path.is_file():
            continue
        filename = path.name
        inspection_match = inspection_pattern.fullmatch(filename)
        if inspection_match:
            date = inspection_match.group(1)
            try:
                datetime.strptime(date, "%Y%m%d")
            except ValueError:
                pass
            else:
                inspection_dates.add(date)

        for file_type, pattern in output_patterns.items():
            match = pattern.fullmatch(filename)
            if match:
                date = match.group(1)
                try:
                    datetime.strptime(date, "%Y%m%d")
                except ValueError:
                    continue
                files_by_type[file_type].append((date, path))
                break

    for file_type, dated_files in files_by_type.items():
        newest_paths = {
            path
            for _, path in sorted(dated_files, reverse=True)[:2]
        }
        for date, path in dated_files:
            if path in newest_paths:
                continue
            if file_type in ("json", "geojson") and date in inspection_dates:
                continue
            path.unlink()


def load_api_key(ocpi_host):
    """Load an OCPI host key from the environment or local .env file."""
    load_env_file()
    env_name = f"{ocpi_host.upper()}_API_KEY"
    env_value = os.environ.get(env_name)
    if env_value is not None:
        api_key = env_value.strip()
        if not api_key:
            raise ValueError(f"{env_name} is set but empty")
        return api_key

    raise KeyError(
        f"No API key configured for {ocpi_host!r}; set {env_name} in the "
        "environment or local .env file"
    )


def load_env_file():
    """Load KEY=VALUE settings from the configured local .env file."""
    configured_path = os.environ.get("EVCHARGING_ENV_FILE")
    env_path = (
        Path(configured_path).expanduser()
        if configured_path
        else Path.home() / ".config" / "evcharging" / ".env"
    )
    try:
        file = env_path.open(encoding="utf-8")
    except FileNotFoundError:
        if configured_path:
            raise
        return

    with file:
        for line_number, line in enumerate(file, start=1):
            entry = line.strip()
            if not entry or entry.startswith("#"):
                continue
            if entry.startswith("export "):
                entry = entry[len("export ") :]

            key, separator, value = entry.partition("=")
            key = key.strip()
            if not separator or not key.isidentifier():
                raise ValueError(
                    f"Invalid .env entry at {env_path}:{line_number}"
                )

            value = value.strip()
            if value.startswith(("'", '"')):
                quote = value[0]
                closing_quote = value.find(quote, 1)
                if closing_quote == -1:
                    raise ValueError(
                        f"Unterminated quoted value at {env_path}:{line_number}"
                    )
                trailing_value = value[closing_quote + 1 :].strip()
                if trailing_value and not trailing_value.startswith("#"):
                    raise ValueError(
                        f"Invalid trailing content at {env_path}:{line_number}"
                    )
                value = value[1:closing_quote]
            else:
                value = value.split(" #", maxsplit=1)[0].rstrip()
            os.environ.setdefault(key, value)


def fetch_locations(url, headers=None, *, data_key=None, page_size=None):
    """Fetch locations, optionally extracting a response key and following offset
    pages.
    """
    response = requests.get(
        url,
        headers=headers,
        timeout=OCPI_REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    locations = payload[data_key] if data_key else payload
    if not isinstance(locations, list):
        raise ValueError("OCPI response locations must be a list")

    if page_size:
        total_count = int(response.headers["X-Total-Count"])
        if total_count < 0:
            raise ValueError("OCPI X-Total-Count must not be negative")
        for offset in range(page_size, total_count, page_size):
            page = requests.get(
                url,
                headers=headers,
                params={"offset": offset},
                timeout=OCPI_REQUEST_TIMEOUT,
            )
            page.raise_for_status()
            page_locations = page.json()[data_key]
            if not isinstance(page_locations, list):
                raise ValueError("OCPI response page locations must be a list")
            locations.extend(page_locations)

        if len(locations) != total_count:
            raise RuntimeError(
                f"OCPI pagination returned {len(locations)} locations but "
                f"X-Total-Count reported {total_count}"
            )

    return locations


def fetch_locations_with_timestamp(
    url, headers=None, *, ocpi_host, data_key=None, page_size=None
):
    """Fetch all locations and return the UTC time the complete response was received."""
    locations = fetch_locations(
        url,
        headers=headers,
        data_key=data_key,
        page_size=page_size,
    )
    validate_unique_location_ids(ocpi_host, locations)
    return locations, datetime.now(timezone.utc)


def validate_unique_location_ids(ocpi_host, locations):
    """Reject missing or duplicate source IDs before processing an OCPI feed."""
    seen_ids = {}
    for index, location in enumerate(locations, start=1):
        if not isinstance(location, dict):
            raise ValueError(
                f"{ocpi_host} API response entry {index} is not a location object"
            )

        location_id = location.get("id")
        if location_id is None:
            raise ValueError(
                f"{ocpi_host} API response entry {index} has no location ID"
            )
        location_ref = str(location_id)
        if not location_ref.strip():
            raise ValueError(
                f"{ocpi_host} API response entry {index} has an empty location ID"
            )
        if location_ref in seen_ids:
            raise ValueError(
                f"{ocpi_host} API response has duplicate location ID "
                f"{location_ref!r} at entries {seen_ids[location_ref]} and {index}"
            )
        seen_ids[location_ref] = index


def upload_review_features_to_supabase(ocpi_host, review_geojson, source_vintage):
    """Insert review features as station tasks using the Supabase service role."""
    rows = []
    for index, feature in enumerate(review_geojson["features"]):
        location_ref = feature.get("properties", {}).get("ref:ocpi:location")
        if location_ref is None or not str(location_ref).strip():
            raise ValueError(
                f"Review feature {index} has no non-empty ref:ocpi:location"
            )
        rows.append(
            {
                "ocpi_host": ocpi_host,
                "location_ref": str(location_ref),
                "feature": feature,
            }
        )

    if not rows:
        return 0
    if source_vintage is None:
        raise ValueError("source_vintage is required for a Supabase upload")

    load_env_file()
    supabase_url = os.environ.get("SUPABASE_URL", "").strip()
    if not supabase_url:
        raise ValueError("SUPABASE_URL is required for a Supabase upload")
    service_role_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not service_role_key:
        raise ValueError("SUPABASE_SERVICE_ROLE_KEY is required for a Supabase upload")

    source_vintage_value = (
        source_vintage.isoformat()
        if isinstance(source_vintage, datetime)
        else source_vintage
    )
    for row in rows:
        row["source_vintage"] = source_vintage_value

    response = requests.post(
        f"{supabase_url.rstrip('/')}/rest/v1/station_tasks",
        json=rows,
        headers={
            "apikey": service_role_key,
            "Authorization": f"Bearer {service_role_key}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        },
        timeout=180,
    )
    response.raise_for_status()
    return len(rows)


def delete_old_station_tasks(ocpi_host, source_vintage):
    """Delete eligible older task versions, preserving active claims and history."""
    if source_vintage is None:
        raise ValueError("source_vintage is required to clean up old station tasks")

    load_env_file()
    supabase_url = os.environ.get("SUPABASE_URL", "").strip()
    if not supabase_url:
        raise ValueError("SUPABASE_URL is required for Supabase cleanup")
    service_role_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not service_role_key:
        raise ValueError("SUPABASE_SERVICE_ROLE_KEY is required for Supabase cleanup")

    source_vintage_value = (
        source_vintage.isoformat()
        if isinstance(source_vintage, datetime)
        else str(source_vintage)
    )
    active_claim_cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=24)
    ).isoformat()
    params = {
        "ocpi_host": f"eq.{ocpi_host}",
        "source_vintage": f"lt.{source_vintage_value}",
        "status": "in.(pending,claimed,superseded)",
        "or": f"(status.neq.claimed,claimed_at.lt.{active_claim_cutoff})",
    }
    headers = {
        "apikey": service_role_key,
        "Authorization": f"Bearer {service_role_key}",
        "Prefer": "count=exact,return=minimal",
    }
    url = f"{supabase_url.rstrip('/')}/rest/v1/station_tasks"
    backoff_seconds = SUPABASE_DELETE_INITIAL_BACKOFF_SECONDS

    for attempt in range(SUPABASE_DELETE_MAX_ATTEMPTS):
        try:
            response = requests.delete(
                url,
                params=params,
                headers=headers,
                timeout=180,
            )
        except (requests.ConnectionError, requests.Timeout) as error:
            if attempt + 1 == SUPABASE_DELETE_MAX_ATTEMPTS:
                raise
            logging.warning(
                "Supabase cleanup request failed (%s); retrying attempt %s/%s "
                "in %s seconds",
                type(error).__name__,
                attempt + 2,
                SUPABASE_DELETE_MAX_ATTEMPTS,
                backoff_seconds,
            )
            time.sleep(backoff_seconds)
            backoff_seconds *= 2
            continue

        if (
            response.status_code in (429, 500, 502, 503, 504)
            and attempt + 1 < SUPABASE_DELETE_MAX_ATTEMPTS
        ):
            retry_after = _retry_after_seconds(response.headers)
            delay = max(backoff_seconds, retry_after)
            logging.warning(
                "Supabase cleanup returned HTTP %s; retrying attempt %s/%s "
                "in %s seconds",
                response.status_code,
                attempt + 2,
                SUPABASE_DELETE_MAX_ATTEMPTS,
                delay,
            )
            time.sleep(delay)
            backoff_seconds *= 2
            continue

        response.raise_for_status()
        content_range = response.headers.get("Content-Range", "")
        count_match = re.search(r"/(\d+)$", content_range)
        return int(count_match.group(1)) if count_match else None

    raise RuntimeError("Supabase cleanup exhausted its retry attempts")


def merge_days(operating_hours):
    """Merge consecutive days with the same hours into ranges."""
    weekday_names = {
        1: "Mo",
        2: "Tu",
        3: "We",
        4: "Th",
        5: "Fr",
        6: "Sa",
        7: "Su",
    }
    merged_hours = []
    previous_day = None

    for day in sorted(operating_hours, key=lambda item: item["weekday"]):
        weekday = weekday_names.get(day["weekday"])
        period_begin = datetime.strptime(day["period_begin"], "%H:%M").strftime(
            "%H:%M"
        )
        period_end = datetime.strptime(day["period_end"], "%H:%M").strftime("%H:%M")
        current_hours = f"{period_begin}-{period_end}"

        if previous_day and previous_day["hours"] == current_hours:
            previous_day["end_weekday"] = weekday
        else:
            if previous_day:
                day_range = previous_day["start_weekday"]
                if previous_day.get("end_weekday"):
                    day_range += f"-{previous_day['end_weekday']}"
                merged_hours.append(f"{day_range} {previous_day['hours']}")
            previous_day = {"start_weekday": weekday, "hours": current_hours}

    if previous_day:
        day_range = previous_day["start_weekday"]
        if previous_day.get("end_weekday"):
            day_range += f"-{previous_day['end_weekday']}"
        merged_hours.append(f"{day_range} {previous_day['hours']}")

    return merged_hours


def opening_hours_tag(opening_times):
    """Convert OCPI opening times to an OpenStreetMap opening_hours value."""
    if opening_times is None:
        return None
    if opening_times["twentyfourseven"]:
        return "24/7"
    return "; ".join(merge_days(opening_times["regular_hours"]))


def connector_tags(site):
    """Build OSM socket count & output tags from active EVSEs and return site max
    power in kW.
    """
    powers_by_socket = {}
    max_power = 0

    for evse in site["evses"]:
        if evse["status"] in ("PLANNED", "REMOVED"):
            continue
        for connector in evse["connectors"]:
            socket = (
                f"{connector['standard']}_{connector['format']}_"
                f"{connector['power_type'][:2]}"
            )
            power = connector["max_electric_power"] / 1000
            max_power = max(max_power, power)
            powers_by_socket.setdefault(socket, []).append(power)

    tags = {}
    for socket, powers in powers_by_socket.items():
        osm_socket = OSM_SOCKET_TYPES.get(socket)
        if osm_socket is None:
            logging.warning("Socket type not found in OSM lookup: %s", socket)
            continue

        power_counts = Counter(powers)
        sorted_powers = sorted(power_counts, reverse=True)
        tags[f"socket:{osm_socket}"] = ";".join(
            str(power_counts[power]) for power in sorted_powers
        )
        tags[f"socket:{osm_socket}:output"] = ";".join(
            f"{int(power) if power.is_integer() else power} kW"
            for power in sorted_powers
        )

    return tags, max_power


def build_feature(site, osm_properties, *, min_power_kw=None):
    """Build an OSM-tagged GeoJSON feature, or return None below the power threshold."""
    socket_tags, max_power = connector_tags(site)
    if min_power_kw is not None and max_power < min_power_kw:
        return None

    properties = {"amenity": "charging_station", **osm_properties}

    opening_hours = opening_hours_tag(site.get("opening_times"))
    if opening_hours is not None:
        properties["opening_hours"] = opening_hours
    properties.update(socket_tags)

    return {
        "type": "Feature",
        "geometry": {
            "type": "Point",
            "coordinates": [
                float(site["coordinates"]["longitude"]),
                float(site["coordinates"]["latitude"]),
            ],
        },
        "properties": properties,
    }


def feature_collection(features):
    """Wrap GeoJSON features in an EPSG:4326 FeatureCollection."""
    return {
        "type": "FeatureCollection",
        "crs": {
            "type": "name",
            "properties": {"name": "EPSG:4326"},
        },
        "features": features,
    }


def write_json(data, filename):
    """Serialize data as JSON and write it to the given filename."""
    with open(filename, "w") as file:
        json.dump(data, file)
