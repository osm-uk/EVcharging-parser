from datetime import datetime

from ocpi_common import (
    build_feature,
    cleanup_ocpi_host_outputs,
    feature_collection,
    fetch_locations_with_timestamp,
    write_ocpi_host_outputs,
)


URL = "https://opendata.motorfuelgroup.net/locations"
SOURCE_REF = (
    "Location ID in the Motor Fuel Group public locations feed. "
    "https://opendata.motorfuelgroup.net/locations"
)


def parse_locations(data):
    features = []
    for site in data:
        if site["publish"] is False:
            continue

        properties = {
            "brand": "MFG EV Power",
            "operator": "MFG EV Power",
            "operator:wikidata": "Q107271358",
            "ref_name:ocpi:location": site["name"],
            "ref:ocpi:location": site["id"],
            "source:ref:ocpi:location": SOURCE_REF,
        }
        feature = build_feature(site, properties)
        if feature is not None:
            features.append(feature)

    return feature_collection(features)


def main():
    data, source_vintage = fetch_locations_with_timestamp(
        URL,
        ocpi_host="motorfuelgroup",
        data_key="data",
    )
    date = datetime.today().strftime("%Y%m%d")
    filenames = write_ocpi_host_outputs(
        "motorfuelgroup",
        data,
        parse_locations(data),
        date,
        include_full_geojson=True,
        include_review=True,
        include_supabase_upload=True,
        source_vintage=source_vintage,
    )
    cleanup_ocpi_host_outputs(
        "motorfuelgroup",
        include_full_geojson=True,
        include_review=True,
    )
    print(f"Created {', '.join(filenames)}")


if __name__ == "__main__":
    main()
