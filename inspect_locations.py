import argparse
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path

from ocpi_common import OSM_SOCKET_TYPES


SUSPICIOUS_TERMS = (
    "duplicate",
    "error",
    "construction",
    "test",
    "temporary",
    "temp",
    "placeholder",
    "demo",
    "example",
    "sample",
    "dummy",
    "cancelled",
    "canceled",
    "closed",
    "removed",
    "decommissioned",
    "maintenance",
    "planned",
    "future",
    "coming soon",
    "out of service",
    "under construction",
    "under maintenance",
)
SUSPICIOUS_NAME_PATTERN = re.compile(
    r"(?<![^\W_])(?:"
    + "|".join(re.escape(term) for term in SUSPICIOUS_TERMS)
    + r")(?![^\W_])",
    re.IGNORECASE,
)
PUBLISH_GROUPS = (
    ("publish_true", "publish=true"),
    ("publish_false", "publish=false"),
    ("publish_missing_or_non_boolean", "publish missing or non-boolean"),
)


def load_locations(path):
    """Load a locations list, accepting either a list or an OCPI data wrapper."""
    with Path(path).open(encoding="utf-8") as file:
        payload = json.load(file)

    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        return payload["data"]
    raise ValueError("JSON root must be a locations list or an object with a data list")


def _site_reference(site, index):
    reference = {"index": index + 1}
    if "id" in site:
        reference["id"] = site["id"]
    if isinstance(site.get("name"), str):
        reference["name"] = site["name"]
    return reference


def _string_value_summary(values):
    counts = Counter(values)
    return [
        {"value": value, "count": count}
        for value, count in sorted(counts.items(), key=lambda item: item[0].casefold())
    ]


def _inspect_entity(sites, entity_field, invalid_site_count):
    missing_object = []
    missing_name = []
    missing_website = []
    names = []
    websites = []

    for index, site in sites:
        reference = _site_reference(site, index)
        entity = site.get(entity_field)
        if not isinstance(entity, dict):
            missing_object.append(reference)
            missing_name.append(reference)
            missing_website.append(reference)
            continue

        name = entity.get("name")
        if not isinstance(name, str) or not name.strip():
            missing_name.append(reference)
        else:
            names.append(name)

        website = entity.get("website")
        if not isinstance(website, str) or not website.strip():
            missing_website.append(reference)
        else:
            websites.append(website)

    name_values = _string_value_summary(names)
    return {
        "missing_object": missing_object,
        "missing_name": missing_name,
        "name_values": name_values,
        "single_name_for_all_sites": len(sites) > 0
        and invalid_site_count == 0
        and not missing_name
        and len(name_values) == 1,
        "missing_website": missing_website,
        "website_values": _string_value_summary(websites),
    }


def _coordinate_issues(coordinates):
    if not isinstance(coordinates, dict):
        return ["coordinates is missing or not an object"]

    issues = []
    for field, minimum, maximum in (
        ("latitude", -90, 90),
        ("longitude", -180, 180),
    ):
        value = coordinates.get(field)
        if value is None:
            issues.append(f"{field} is missing")
            continue
        if isinstance(value, bool):
            issues.append(f"{field} is not numeric")
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            issues.append(f"{field} is not numeric")
            continue
        if not math.isfinite(number) or not minimum <= number <= maximum:
            issues.append(f"{field} is outside the valid range")

    return issues


def _status_label(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _inspect_connectors(sites):
    checked_count = 0
    expected_type_counts = Counter()
    unexpected_type_counts = Counter()
    unexpected = []
    invalid_type_fields = []
    powers = []
    invalid_power_values = []

    for index, site in sites:
        reference = _site_reference(site, index)
        evses = site.get("evses")
        if not isinstance(evses, list):
            continue

        for evse_index, evse in enumerate(evses):
            if not isinstance(evse, dict):
                continue
            connectors = evse.get("connectors")
            if not isinstance(connectors, list):
                continue

            for connector_index, connector in enumerate(connectors):
                connector_reference = {
                    **reference,
                    "evse_index": evse_index,
                    "connector_index": connector_index,
                }
                if not isinstance(connector, dict):
                    invalid_type_fields.append(
                        {
                            **connector_reference,
                            "invalid_fields": ["connector is not an object"],
                        }
                    )
                    continue

                checked_count += 1
                type_fields = ("standard", "format", "power_type")
                invalid_fields = [
                    field
                    for field in type_fields
                    if not isinstance(connector.get(field), str)
                    or not connector[field]
                ]
                if invalid_fields:
                    invalid_type_fields.append(
                        {
                            **connector_reference,
                            "invalid_fields": invalid_fields,
                        }
                    )
                else:
                    connector_type = (
                        f"{connector['standard']}_{connector['format']}_"
                        f"{connector['power_type'][:2]}"
                    )
                    if connector_type in OSM_SOCKET_TYPES:
                        expected_type_counts[connector_type] += 1
                    else:
                        unexpected_type_counts[connector_type] += 1
                        unexpected.append(
                            {
                                **connector_reference,
                                "connector_type": connector_type,
                            }
                        )

                power = connector.get("max_electric_power")
                is_valid_power = (
                    isinstance(power, (int, float))
                    and not isinstance(power, bool)
                    and (isinstance(power, int) or math.isfinite(power))
                )
                if is_valid_power:
                    powers.append(power)
                else:
                    invalid_power = {**connector_reference}
                    invalid_power["value"] = (
                        power if "max_electric_power" in connector else "missing"
                    )
                    invalid_power_values.append(invalid_power)

    return {
        "expected_types": sorted(OSM_SOCKET_TYPES),
        "checked_count": checked_count,
        "expected_type_counts": [
            {"type": connector_type, "count": count}
            for connector_type, count in sorted(expected_type_counts.items())
        ],
        "unexpected_type_counts": [
            {"type": connector_type, "count": count}
            for connector_type, count in sorted(unexpected_type_counts.items())
        ],
        "unexpected": unexpected,
        "invalid_type_fields": invalid_type_fields,
        "max_electric_power": {
            "valid_count": len(powers),
            "minimum": min(powers) if powers else None,
            "maximum": max(powers) if powers else None,
            "invalid_values": invalid_power_values,
        },
    }


def inspect_locations(locations):
    """Return a structured report grouped by each site's publish value."""
    if not isinstance(locations, list):
        raise ValueError("locations must be a list")

    grouped_sites = {key: [] for key, _ in PUBLISH_GROUPS}
    grouped_invalid_entries = {key: [] for key, _ in PUBLISH_GROUPS}
    for index, site in enumerate(locations):
        if isinstance(site, dict) and site.get("publish") is True:
            group_key = "publish_true"
        elif isinstance(site, dict) and site.get("publish") is False:
            group_key = "publish_false"
        else:
            group_key = "publish_missing_or_non_boolean"

        if isinstance(site, dict):
            grouped_sites[group_key].append((index, site))
        else:
            grouped_invalid_entries[group_key].append(
                {"index": index + 1, "value_type": type(site).__name__}
            )

    return {
        "entry_count": len(locations),
        "groups": {
            key: _inspect_location_group(
                grouped_sites[key], grouped_invalid_entries[key]
            )
            for key, _ in PUBLISH_GROUPS
        },
    }


def _inspect_location_group(sites, invalid_site_entries):
    party_ids = []
    missing_party_id = []
    invalid_party_id = []
    missing_publish = []
    non_boolean_publish = []
    publish_true_count = 0
    publish_false_count = 0
    missing_names = []
    non_string_names = []
    names_not_starting_with_letter = []
    names_with_unusual_characters = []
    names_with_suspicious_terms = []
    coordinate_problems = []

    checked_evse_sites = 0
    skipped_publish_false_sites = 0
    missing_or_invalid_evse_arrays = []
    non_object_evses = []
    missing_evse_status = []
    invalid_evse_status = []
    evse_status_counts = Counter()

    for index, site in sites:
        reference = _site_reference(site, index)

        party_id = site.get("party_id")
        if "party_id" not in site or party_id is None:
            missing_party_id.append(reference)
        elif not isinstance(party_id, str):
            invalid_party_id.append(reference)
        elif not party_id.strip():
            missing_party_id.append(reference)
        else:
            party_ids.append(party_id)

        if "publish" not in site:
            missing_publish.append(reference)
        elif not isinstance(site["publish"], bool):
            non_boolean_publish.append(reference)
        elif site["publish"]:
            publish_true_count += 1
        else:
            publish_false_count += 1

        name = site.get("name")
        if name is None or (isinstance(name, str) and not name.strip()):
            missing_names.append(reference)
        elif not isinstance(name, str):
            non_string_names.append(reference)
        else:
            if not name[0].isalpha():
                names_not_starting_with_letter.append(reference)

            unusual_characters = sorted(
                {
                    character
                    for character in name
                    if not character.isalnum() and not character.isspace()
                },
                key=ord,
            )
            if unusual_characters:
                names_with_unusual_characters.append(
                    {**reference, "characters": unusual_characters}
                )

            suspicious_terms = sorted(
                {
                    match.group(0).lower()
                    for match in SUSPICIOUS_NAME_PATTERN.finditer(name)
                }
            )
            if suspicious_terms:
                names_with_suspicious_terms.append(
                    {**reference, "terms": suspicious_terms}
                )

        issues = _coordinate_issues(site.get("coordinates"))
        if issues:
            coordinate_problems.append({**reference, "issues": issues})

        if site.get("publish") is False:
            skipped_publish_false_sites += 1
            continue

        checked_evse_sites += 1
        evses = site.get("evses")
        if not isinstance(evses, list):
            missing_or_invalid_evse_arrays.append(reference)
            continue

        for evse_index, evse in enumerate(evses):
            evse_reference = {**reference, "evse_index": evse_index}
            if not isinstance(evse, dict):
                non_object_evses.append(
                    {**evse_reference, "value_type": type(evse).__name__}
                )
                continue
            if "status" not in evse:
                missing_evse_status.append(evse_reference)
                continue

            status = evse["status"]
            evse_status_counts[_status_label(status)] += 1
            if not isinstance(status, str) or not status.strip():
                invalid_evse_status.append(evse_reference)

    party_id_values = _string_value_summary(party_ids)
    reportable_sites = len(sites)
    invalid_site_count = len(invalid_site_entries)
    evse_status_values = [
        {"value": json.loads(value), "count": count}
        for value, count in sorted(evse_status_counts.items())
    ]

    return {
        "entry_count": reportable_sites + invalid_site_count,
        "site_count": reportable_sites,
        "invalid_site_entries": invalid_site_entries,
        "party_id": {
            "missing": missing_party_id,
            "invalid": invalid_party_id,
            "values": party_id_values,
            "single_value_for_all_sites": reportable_sites > 0
            and invalid_site_count == 0
            and not missing_party_id
            and not invalid_party_id
            and len(party_id_values) == 1,
        },
        "publish": {
            "missing": missing_publish,
            "non_boolean": non_boolean_publish,
            "true_count": publish_true_count,
            "false_count": publish_false_count,
        },
        "name": {
            "missing_or_empty": missing_names,
            "non_string": non_string_names,
            "not_starting_with_letter": names_not_starting_with_letter,
            "unusual_characters": names_with_unusual_characters,
            "suspicious_terms": names_with_suspicious_terms,
        },
        "coordinates": {
            "valid_count": reportable_sites - len(coordinate_problems),
            "missing_or_invalid": coordinate_problems,
        },
        "operator": _inspect_entity(sites, "operator", invalid_site_count),
        "owner": _inspect_entity(sites, "owner", invalid_site_count),
        "evses": {
            "checked_site_count": checked_evse_sites,
            "skipped_publish_false_site_count": skipped_publish_false_sites,
            "missing_or_invalid_array": missing_or_invalid_evse_arrays,
            "non_object_entries": non_object_evses,
            "missing_status": missing_evse_status,
            "invalid_status": invalid_evse_status,
            "status_values": evse_status_values,
        },
        "connectors": _inspect_connectors(sites),
    }


def _format_site_reference(entry):
    label = f"site #{entry.get('index', '?')}"
    if "id" in entry:
        label += f" id={entry['id']!r}"
    if "name" in entry:
        label += f" name={entry['name']!r}"
    details = [
        f"{key}={value!r}"
        for key, value in entry.items()
        if key not in ("index", "id", "name")
    ]
    if details:
        label += " (" + ", ".join(details) + ")"
    return label


def _append_issue_section(lines, title, entries):
    lines.append(f"{title}: {len(entries)}")
    for entry in entries:
        lines.append(f"  - {_format_site_reference(entry)}")


def _format_values(values):
    if not values:
        return "none"
    return ", ".join(f"{item['value']!r} ({item['count']})" for item in values)


def _format_group_text_report(report):
    lines = [
        f"Entries: {report['entry_count']} (site objects: {report['site_count']})"
    ]
    _append_issue_section(
        lines, "Invalid non-object entries", report["invalid_site_entries"]
    )

    party_id = report["party_id"]
    lines.append(
        "party_id: "
        f"{len(party_id['missing'])} missing/empty, "
        f"{len(party_id['invalid'])} invalid; "
        f"values: {_format_values(party_id['values'])}; "
        f"one value on every site: {party_id['single_value_for_all_sites']}"
    )
    _append_issue_section(lines, "Missing/empty party_id", party_id["missing"])
    _append_issue_section(lines, "Invalid party_id", party_id["invalid"])

    publish = report["publish"]
    lines.append(
        "publish: "
        f"{len(publish['missing'])} missing, "
        f"{len(publish['non_boolean'])} non-boolean, "
        f"{publish['true_count']} true, {publish['false_count']} false"
    )
    _append_issue_section(lines, "Missing publish", publish["missing"])
    _append_issue_section(lines, "Non-boolean publish", publish["non_boolean"])

    name = report["name"]
    lines.append(
        "name: "
        f"{len(name['missing_or_empty'])} missing/empty, "
        f"{len(name['non_string'])} non-string, "
        f"{len(name['not_starting_with_letter'])} not starting with a letter, "
        f"{len(name['unusual_characters'])} with non-alphanumeric/non-whitespace "
        f"characters, {len(name['suspicious_terms'])} with suspicious terms"
    )
    for key, title in (
        ("missing_or_empty", "Missing/empty names"),
        ("non_string", "Non-string names"),
        ("not_starting_with_letter", "Names not starting with a letter"),
        ("unusual_characters", "Names with unusual characters"),
        ("suspicious_terms", "Names with suspicious terms"),
    ):
        _append_issue_section(lines, title, name[key])

    coordinates = report["coordinates"]
    lines.append(
        f"coordinates: {coordinates['valid_count']} valid, "
        f"{len(coordinates['missing_or_invalid'])} missing/invalid"
    )
    _append_issue_section(
        lines, "Missing/invalid coordinates", coordinates["missing_or_invalid"]
    )

    for field in ("operator", "owner"):
        entity = report[field]
        lines.append(
            f"{field}: {len(entity['missing_object'])} missing/non-object, "
            f"{len(entity['missing_name'])} missing/empty name; "
            f"names: {_format_values(entity['name_values'])}; "
            f"one name on every site: {entity['single_name_for_all_sites']}; "
            f"{len(entity['missing_website'])} missing/empty website; "
            f"websites: {_format_values(entity['website_values'])}"
        )
        _append_issue_section(
            lines, f"Missing/non-object {field}", entity["missing_object"]
        )
        _append_issue_section(
            lines, f"Missing/empty {field} name", entity["missing_name"]
        )
        _append_issue_section(
            lines, f"Missing/empty {field} website", entity["missing_website"]
        )

    evses = report["evses"]
    lines.append(
        "evses: "
        f"{evses['checked_site_count']} sites checked, "
        f"{evses['skipped_publish_false_site_count']} publish=false sites skipped; "
        f"statuses: {_format_values(evses['status_values'])}"
    )
    _append_issue_section(
        lines, "Missing/non-list evses array", evses["missing_or_invalid_array"]
    )
    _append_issue_section(lines, "Non-object EVSE entries", evses["non_object_entries"])
    _append_issue_section(lines, "EVSEs missing status", evses["missing_status"])
    _append_issue_section(lines, "EVSEs with invalid status", evses["invalid_status"])

    connectors = report["connectors"]
    unexpected_count = sum(
        item["count"] for item in connectors["unexpected_type_counts"]
    )
    lines.append(
        f"connectors: {connectors['checked_count']} checked, "
        f"{len(connectors['invalid_type_fields'])} with invalid type fields, "
        f"{unexpected_count} not in OSM_SOCKET_TYPES "
        f"({len(connectors['unexpected_type_counts'])} distinct types)"
    )
    lines.append(
        "Expected connector types: " + ", ".join(connectors["expected_types"])
    )
    for type_summary in connectors["unexpected_type_counts"]:
        lines.append(
            f"Unexpected type {type_summary['type']!r}: "
            f"{type_summary['count']} connector(s)"
        )
        for connector in connectors["unexpected"]:
            if connector["connector_type"] == type_summary["type"]:
                lines.append(f"  - {_format_site_reference(connector)}")
    _append_issue_section(
        lines, "Connectors with invalid type fields", connectors["invalid_type_fields"]
    )

    power = connectors["max_electric_power"]
    if power["valid_count"]:
        lines.append(
            "max_electric_power: "
            f"min={power['minimum']} W, max={power['maximum']} W "
            f"({power['valid_count']} numeric values)"
        )
    else:
        lines.append("max_electric_power: no numeric values found")
    _append_issue_section(
        lines, "Missing/invalid max_electric_power", power["invalid_values"]
    )
    return "\n".join(lines)


def format_text_report(report, source):
    """Format an inspection report split by publish value."""
    lines = [
        f"OCPI location inspection: {source}",
        f"Total entries: {report['entry_count']}",
    ]
    for part_number, (key, title) in enumerate(PUBLISH_GROUPS, start=1):
        group_report = report["groups"][key]
        count = group_report["entry_count"]
        entry_word = "entry" if count == 1 else "entries"
        lines.extend(
            [
                "",
                f"Part {part_number}: {title} ({count} {entry_word})",
                _format_group_text_report(group_report),
            ]
        )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Inspect a downloaded OCPI locations JSON file."
    )
    parser.add_argument("locations_json", help="Path to a locations JSON file")
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Report format (default: text)",
    )
    args = parser.parse_args(argv)

    try:
        locations = load_locations(args.locations_json)
    except (OSError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: error: {error}\n")

    report = inspect_locations(locations)
    text_report = format_text_report(report, args.locations_json)
    input_path = Path(args.locations_json)
    inspection_path = input_path.with_name(
        f"{input_path.stem}-inspection.txt"
    )
    inspection_path.write_text(text_report, encoding="utf-8")

    if args.format == "json":
        print(
            json.dumps(
                {"source": str(args.locations_json), **report},
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        print(text_report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
