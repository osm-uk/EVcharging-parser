from datetime import datetime

from ocpi_common import (
    build_feature,
    cleanup_ocpi_host_outputs,
    feature_collection,
    fetch_locations_with_timestamp,
    load_api_key,
    write_ocpi_host_outputs,
)


URL = "https://api.gridserve.com/ocpi/v1/locations"
BRAND = "Gridserve"
SOURCE_REF = (
    "Location ID in the Gridserve Open Data API released to comply with "
    "The Public Charge Point Regulations 2023. https://gridserve.com/open-data/"
)


def parse_locations(data):
    features = []
    for site in data:
        if site["publish"] is False:
            continue
        if site["name"].startswith("_"):
            continue
        if site["name"] == "Liverpool John Lennon Airport - Duplicate":
            continue

        properties = {
            "brand": BRAND,
            "brand:wikidata": "Q89575318",
            "operator": "Gridserve",
            "operator:wikidata": "Q89575318",
            "ref:ocpi:location": site["id"],
            "ref_name:ocpi:location": site["name"],
            "source:ref:ocpi:location": SOURCE_REF,
            "website": "https://electrichighway.gridserve.com",
            "phone": "+44 800 240 4242",
        }

        location_name = site["name"]
        #if len(location_name) > 3 and location_name[3] == "-":
        #    properties["ref_name:ocpi:location"] =  = location_name[5:]
        if location_name.endswith("Electric Forecourt"):
            properties["name"] = f"Gridserve {location_name}"
        if location_name.startswith("eHGV"):
            properties["motorcar"] = "no"
            properties["hgv"] = "designated"
            properties["coach"] = "yes"

        feature = build_feature(site, properties)
        if feature is not None:
            features.append(feature)

    return feature_collection(features)


def main():
    data, source_vintage = fetch_locations_with_timestamp(
        URL,
        headers={"ec-subscription-key": load_api_key("gridserve")},
        ocpi_host="gridserve",
    )
    date = datetime.today().strftime("%Y%m%d")
    filenames = write_ocpi_host_outputs(
        "gridserve",
        data,
        parse_locations(data),
        date,
        include_full_geojson=True,
        include_review=True,
        include_supabase_upload=True,
        source_vintage=source_vintage,
    )
    cleanup_ocpi_host_outputs("gridserve")
    print(f"Created {', '.join(filenames)}")


if __name__ == "__main__":
    main()
