from datetime import datetime

from ocpi_common import (
    build_feature,
    cleanup_ocpi_host_outputs,
    feature_collection,
    fetch_locations_with_timestamp,
    write_ocpi_host_outputs,
)


URL = "https://opendata.geniepoint.co.uk/locations"
BRAND = "GeniePoint"
OPERATOR = "GeniePoint"
SOURCE_REF = (
    "Location ID in the Open Data API released to comply with "
    "The Public Charge Point Regulations 2023"
)


def parse_locations(data):
    features = []
    for site in data:
        if site["publish"] is False:
            continue

        properties = {
            "brand": BRAND,
            "brand:wikidata": "Q111363966",
            "operator": OPERATOR,
            "operator:wikidata": "Q111363966",
            "ref:ocpi:location": site["id"],
            "ref_name:ocpi:location": site["name"],
            "source:ref:ocpi:location": SOURCE_REF,
        }
        feature = build_feature(site, properties, min_power_kw=50)
        if feature is not None:
            features.append(feature)

    return feature_collection(features)


def main():
    data, source_vintage = fetch_locations_with_timestamp(
        URL,
        ocpi_host="geniepoint",
        data_key="data",
    )
    date = datetime.today().strftime("%Y%m%d")
    filenames = write_ocpi_host_outputs(
        "geniepoint",
        data,
        parse_locations(data),
        date,
        include_full_geojson=True,
        include_review=True,
        include_supabase_upload=True,
        source_vintage=source_vintage,
    )
    cleanup_ocpi_host_outputs(
        "geniepoint",
        include_full_geojson=False,
        include_review=False,
    )
    print(f"Created {', '.join(filenames)}")


if __name__ == "__main__":
    main()
