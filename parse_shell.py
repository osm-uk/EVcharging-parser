from datetime import datetime

from ocpi_common import (
    build_feature,
    cleanup_ocpi_host_outputs,
    feature_collection,
    fetch_locations_with_timestamp,
    load_api_key,
    write_ocpi_host_outputs,
)


URL = "https://open-chargepoints.com/api/ocpi/cpo/2.2.1/locations"
BRAND = "Shell Recharge"
SOURCE_REF = (
    "Location ID in the Open Data API released to comply with "
    "The Public Charge Point Regulations 2023"
)
OPERATOR_WIKIDATA = {
    "Ubitricity": "Q113699692",
    "Shell Recharge": "Q105883058",
}


def parse_locations(data):
    features = []
    for site in data:
        if site["publish"] is False:
            continue

        site_operator = site["operator"]["name"]
        properties = {
            "brand": BRAND,
            "brand:wikidata": "Q105883058",
            "ref:ocpi:location": site["id"],
            "ref_name:ocpi:location": site["name"],
            "source:ref:ocpi:location": SOURCE_REF,
            "operator": site_operator,
        }
        operator_wikidata = OPERATOR_WIKIDATA.get(site_operator)
        if operator_wikidata:
            properties["operator:wikidata"] = operator_wikidata

        feature = build_feature(site, properties, min_power_kw=50)
        if feature is not None:
            features.append(feature)

    return feature_collection(features)


def main():
    data, source_vintage = fetch_locations_with_timestamp(
        URL,
        headers={"Authorization": f"Token {load_api_key('shell')}"},
        ocpi_host="shell",
        data_key="data",
        page_size=1000,
    )
    date = datetime.today().strftime("%Y%m%d")
    filenames = write_ocpi_host_outputs(
        "shell",
        data,
        parse_locations(data),
        date,
        include_full_geojson=True,
        include_review=True,
        include_supabase_upload=True,
        source_vintage=source_vintage,
    )
    cleanup_ocpi_host_outputs("shell")
    print(f"Created {', '.join(filenames)}")


if __name__ == "__main__":
    main()
