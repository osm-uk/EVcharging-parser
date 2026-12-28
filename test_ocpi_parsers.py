import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from ocpi_common import (
    build_feature,
    cleanup_ocpi_host_outputs,
    compare_with_osm,
    delete_old_station_tasks,
    feature_collection,
    fetch_locations,
    fetch_locations_with_timestamp,
    fetch_uk_osm_charging_stations,
    load_api_key,
    upload_review_features_to_supabase,
    write_ocpi_host_outputs,
)
from inspect_locations import (
    format_text_report,
    inspect_locations,
    main as inspect_locations_main,
)
from parse_geniepoint import parse_locations as parse_geniepoint
from parse_gridserve import parse_locations as parse_gridserve
from parse_motorfuelgroup import (
    main as parse_motorfuelgroup_main,
    parse_locations as parse_motorfuelgroup,
)
from parse_shell import parse_locations as parse_shell


def make_site(name="Test site", power=100_000):
    return {
        "id": "site-1",
        "name": name,
        "publish": True,
        "coordinates": {"longitude": "-1.2", "latitude": "52.3"},
        "opening_times": {"twentyfourseven": True, "regular_hours": []},
        "evses": [
            {
                "status": "AVAILABLE",
                "connectors": [
                    {
                        "standard": "IEC_62196_T2_COMBO",
                        "format": "CABLE",
                        "power_type": "DC",
                        "max_electric_power": power,
                    }
                ],
            }
        ],
    }


def make_overpass_response(status_code, data=None, headers=None):
    response = Mock()
    response.status_code = status_code
    response.headers = headers or {}
    if data is not None:
        response.json.return_value = data
    return response


class SharedParserTests(unittest.TestCase):
    def test_cleanup_removes_only_old_host_outputs(self):
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            filenames = [
                "shell-20240101.json",
                "shell-20250101.json",
                "shell-20260101.json",
                "shell-20270101.json",
                "shell-20240101.geojson",
                "shell-20250101.geojson",
                "shell-20260101.geojson",
                "shell-20270101.geojson",
                "shell-review-20240101.geojson",
                "shell-review-20250101.geojson",
                "shell-review-20260101.geojson",
                "shell-20250101-inspection.txt",
                "shell-other-20240101.json",
                "shell2-20240101.json",
                "gridserve-20240101.json",
            ]
            for filename in filenames:
                (output_dir / filename).touch()

            cleanup_ocpi_host_outputs("shell", output_dir)

            remaining = {path.name for path in output_dir.iterdir()}
            self.assertEqual(
                remaining,
                {
                    "shell-20250101.json",
                    "shell-20260101.json",
                    "shell-20270101.json",
                    "shell-20250101.geojson",
                    "shell-20260101.geojson",
                    "shell-20270101.geojson",
                    "shell-review-20250101.geojson",
                    "shell-review-20260101.geojson",
                    "shell-20250101-inspection.txt",
                    "shell-other-20240101.json",
                    "shell2-20240101.json",
                    "gridserve-20240101.json",
                },
            )

    @patch("parse_motorfuelgroup.cleanup_ocpi_host_outputs")
    @patch(
        "parse_motorfuelgroup.write_ocpi_host_outputs",
        return_value=[
            "motorfuelgroup-20261224.json",
            "motorfuelgroup-20261224.geojson",
            "motorfuelgroup-review-20261224.geojson",
        ],
    )
    @patch(
        "parse_motorfuelgroup.fetch_locations_with_timestamp",
        return_value=([{"id": "30"}], datetime(2026, 12, 24, tzinfo=timezone.utc)),
    )
    def test_motorfuelgroup_writes_review_and_upload_with_source_vintage(
        self, fetch, write_outputs, cleanup
    ):
        location = make_site()
        source_vintage = datetime(2026, 12, 24, tzinfo=timezone.utc)
        fetch.return_value = ([location], source_vintage)
        parse_motorfuelgroup_main()

        fetch.assert_called_once_with(
            "https://opendata.motorfuelgroup.net/locations",
            ocpi_host="motorfuelgroup",
            data_key="data",
        )
        self.assertEqual(write_outputs.call_args.args[:2], ("motorfuelgroup", [location]))
        features = write_outputs.call_args.args[2]["features"]
        self.assertEqual(features[0]["properties"]["ref:ocpi:location"], "site-1")
        self.assertTrue(write_outputs.call_args.kwargs["include_full_geojson"])
        self.assertTrue(write_outputs.call_args.kwargs["include_review"])
        self.assertTrue(write_outputs.call_args.kwargs["include_supabase_upload"])
        self.assertEqual(
            write_outputs.call_args.kwargs["source_vintage"],
            source_vintage,
        )
        cleanup.assert_called_once_with(
            "motorfuelgroup",
            include_full_geojson=True,
            include_review=True,
        )

    def test_cleanup_only_targets_enabled_output_types(self):
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            filenames = [
                "geniepoint-20240101.json",
                "geniepoint-20250101.json",
                "geniepoint-20260101.json",
                "geniepoint-20240101.geojson",
                "geniepoint-review-20240101.geojson",
            ]
            for filename in filenames:
                (output_dir / filename).touch()

            cleanup_ocpi_host_outputs(
                "geniepoint",
                output_dir,
                include_full_geojson=False,
                include_review=False,
            )

            self.assertEqual(
                {path.name for path in output_dir.iterdir()},
                {
                    "geniepoint-20250101.json",
                    "geniepoint-20260101.json",
                    "geniepoint-20240101.geojson",
                    "geniepoint-review-20240101.geojson",
                },
            )

    def test_inspect_locations_reports_requested_data_anomalies(self):
        locations = [
            {
                "id": "site-1",
                "party_id": "GBR",
                "publish": True,
                "name": "Gridserve Test & Charge",
                "coordinates": {"latitude": "52.3", "longitude": "-1.2"},
                "operator": {"name": "Gridserve", "website": "https://example.test"},
                "owner": {"name": "Gridserve"},
                "evses": [
                    {
                        "status": "AVAILABLE",
                        "connectors": [
                            {
                                "standard": "IEC_62196_T2_COMBO",
                                "format": "CABLE",
                                "power_type": "DC",
                                "max_electric_power": 100_000,
                            }
                        ],
                    },
                    {},
                ],
            },
            {
                "id": "site-2",
                "party_id": "OTHER",
                "publish": False,
                "name": "2A Duplicate",
                "operator": {"name": "Other"},
                "owner": {"name": "Other", "website": "https://example.test"},
                "evses": [
                    {
                        "connectors": [
                            {
                                "standard": "EXAMPLE",
                                "format": "CABLE",
                                "power_type": "DC",
                                "max_electric_power": 22_000,
                            },
                            {
                                "standard": "IEC_62196_T2_COMBO",
                                "format": "CABLE",
                                "power_type": "DC",
                            },
                        ]
                    }
                ],
            },
            {
                "id": "site-3",
                "publish": "false",
                "name": "_Error",
                "coordinates": {"latitude": "north"},
                "operator": None,
                "owner": {},
                "evses": [
                    {
                        "connectors": [
                            {
                                "standard": "CHADEMO",
                                "format": "CABLE",
                                "power_type": "DC",
                                "max_electric_power": 50_000,
                            },
                            {
                                "standard": "IEC_62196_T2",
                                "format": "SOCKET",
                                "power_type": "AC_3_PHASE",
                                "max_electric_power": 50_000,
                            },
                        ]
                    }
                ],
            },
        ]

        report = inspect_locations(locations)
        published = report["groups"]["publish_true"]
        unpublished = report["groups"]["publish_false"]
        unknown_publish = report["groups"]["publish_missing_or_non_boolean"]

        self.assertEqual(report["entry_count"], 3)
        self.assertEqual(published["party_id"]["values"][0]["value"], "GBR")
        self.assertEqual(len(unknown_publish["party_id"]["missing"]), 1)
        self.assertEqual(len(unknown_publish["publish"]["non_boolean"]), 1)
        self.assertEqual(len(unpublished["name"]["not_starting_with_letter"]), 1)
        self.assertEqual(len(published["name"]["unusual_characters"]), 1)
        self.assertEqual(
            {
                issue["name"]
                for group in report["groups"].values()
                for issue in group["name"]["suspicious_terms"]
            },
            {"Gridserve Test & Charge", "2A Duplicate", "_Error"},
        )
        self.assertEqual(published["coordinates"]["valid_count"], 1)
        self.assertEqual(len(unknown_publish["coordinates"]["missing_or_invalid"]), 1)
        self.assertEqual(len(unknown_publish["operator"]["missing_object"]), 1)
        self.assertEqual(len(unpublished["operator"]["missing_website"]), 1)
        self.assertEqual(len(unknown_publish["owner"]["missing_name"]), 1)
        self.assertEqual(published["evses"]["checked_site_count"], 1)
        self.assertEqual(unpublished["evses"]["skipped_publish_false_site_count"], 1)
        self.assertEqual(len(published["evses"]["missing_status"]), 1)
        self.assertEqual(
            published["evses"]["status_values"],
            [{"value": "AVAILABLE", "count": 1}],
        )
        self.assertEqual(published["connectors"]["checked_count"], 1)
        self.assertEqual(
            published["connectors"]["max_electric_power"]["minimum"], 100_000
        )
        self.assertEqual(
            published["connectors"]["max_electric_power"]["maximum"], 100_000
        )
        self.assertEqual(
            unpublished["connectors"]["unexpected_type_counts"],
            [{"type": "EXAMPLE_CABLE_DC", "count": 1}],
        )
        self.assertEqual(
            unpublished["connectors"]["max_electric_power"]["minimum"], 22_000
        )
        self.assertEqual(
            unpublished["connectors"]["max_electric_power"]["maximum"], 22_000
        )
        self.assertEqual(
            len(unpublished["connectors"]["max_electric_power"]["invalid_values"]),
            1,
        )
        self.assertEqual(
            unknown_publish["connectors"]["expected_type_counts"],
            [
                {"type": "CHADEMO_CABLE_DC", "count": 1},
                {"type": "IEC_62196_T2_SOCKET_AC", "count": 1},
            ],
        )
        self.assertEqual(
            unknown_publish["connectors"]["max_electric_power"]["minimum"], 50_000
        )
        self.assertEqual(
            unknown_publish["connectors"]["max_electric_power"]["maximum"], 50_000
        )

        text_report = format_text_report(report, "locations.json")
        self.assertIn("Part 1: publish=true (1 entry)", text_report)
        self.assertIn("Part 2: publish=false (1 entry)", text_report)
        self.assertIn(
            "Part 3: publish missing or non-boolean (1 entry)",
            text_report,
        )
        self.assertIn("Unexpected type 'EXAMPLE_CABLE_DC': 1 connector(s)", text_report)

    def test_inspect_locations_writes_text_report_next_to_input(self):
        with TemporaryDirectory() as directory:
            input_path = Path(directory) / "motorfuelgroup-20261224.json"
            input_path.write_text(
                json.dumps([{"id": "site-1", "name": "Example", "publish": True}]),
                encoding="utf-8",
            )
            output_path = Path(directory) / "motorfuelgroup-20261224-inspection.txt"
            stdout = StringIO()

            with redirect_stdout(stdout):
                inspect_locations_main([str(input_path)])

            self.assertTrue(output_path.is_file())
            text_report = output_path.read_text(encoding="utf-8")
            self.assertIn("Total entries: 1", text_report)
            self.assertEqual(stdout.getvalue().strip(), text_report)

    def test_load_api_key_from_environment(self):
        with patch.dict(
            "os.environ",
            {"GRIDSERVE_API_KEY": " gridserve-test-key "},
            clear=True,
        ):
            self.assertEqual(load_api_key("gridserve"), "gridserve-test-key")

    def test_load_api_key_from_env_file(self):
        with TemporaryDirectory() as directory:
            env_path = Path(directory) / ".env"
            env_path.write_text(
                "# OCPI keys\n"
                'COMMUNITYSHELL_API_KEY="shell-test-key" # API credential\n',
                encoding="utf-8",
            )
            with patch.dict(
                "os.environ",
                {"EVCHARGING_ENV_FILE": str(env_path)},
                clear=True,
            ):
                self.assertEqual(
                    load_api_key("communityshell"),
                    "shell-test-key",
                )

    @patch("ocpi_common.requests.post")
    def test_supabase_upload_loads_credentials_from_env_file(self, post):
        with TemporaryDirectory() as directory:
            env_path = Path(directory) / ".env"
            env_path.write_text(
                "SUPABASE_URL=https://example.supabase.co\n"
                "SUPABASE_SERVICE_ROLE_KEY=service-role-key\n",
                encoding="utf-8",
            )
            feature = {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [0, 0]},
                "properties": {"ref:ocpi:location": "site-1"},
            }
            with patch.dict(
                "os.environ",
                {"EVCHARGING_ENV_FILE": str(env_path)},
                clear=True,
            ):
                upload_review_features_to_supabase(
                    "shell",
                    feature_collection([feature]),
                    datetime(2026, 12, 22, tzinfo=timezone.utc),
                )

        self.assertEqual(
            post.call_args.args[0],
            "https://example.supabase.co/rest/v1/station_tasks",
        )
        self.assertEqual(
            post.call_args.kwargs["headers"]["apikey"],
            "service-role-key",
        )

    def test_build_feature_formats_connectors_and_opening_hours(self):
        site = make_site()
        site["evses"].append(
            {
                "status": "PLANNED",
                "connectors": [
                    {
                        "standard": "CHADEMO",
                        "format": "CABLE",
                        "power_type": "DC",
                        "max_electric_power": 350_000,
                    }
                ],
            }
        )
        site["evses"][0]["connectors"].append(
            {
                "standard": "IEC_62196_T2_COMBO",
                "format": "CABLE",
                "power_type": "DC",
                "max_electric_power": 50_000,
            }
        )

        feature = build_feature(site, {"brand": "Example"})

        self.assertEqual(feature["properties"]["socket:type2_combo"], "1;1")
        self.assertEqual(
            feature["properties"]["socket:type2_combo:output"], "100 kW;50 kW"
        )
        self.assertNotIn("socket:chademo", feature["properties"])
        self.assertEqual(feature["properties"]["opening_hours"], "24/7")
        self.assertEqual(feature["geometry"]["coordinates"], [-1.2, 52.3])

    def test_build_feature_applies_power_threshold(self):
        self.assertIsNone(build_feature(make_site(power=49_000), {}, min_power_kw=50))
        self.assertIsNotNone(
            build_feature(make_site(power=50_000), {}, min_power_kw=50)
        )

    def test_build_feature_does_not_add_ocpi_reference_tags(self):
        feature = build_feature(make_site(), {"brand": "Example"})

        self.assertNotIn("ref:ocpi:location", feature["properties"])
        self.assertNotIn("ref_name:ocpi:location", feature["properties"])

    @patch("ocpi_common.requests.get")
    def test_fetch_locations_follows_offset_pagination(self, get):
        first_page = Mock()
        first_page.headers = {"X-Total-Count": "1501"}
        first_page.json.return_value = {"data": list(range(1000))}
        second_page = Mock()
        second_page.json.return_value = {"data": list(range(1000, 1501))}
        get.side_effect = [first_page, second_page]

        locations = fetch_locations(
            "https://example.test/locations",
            headers={"Authorization": "Token example"},
            data_key="data",
            page_size=1000,
        )

        self.assertEqual(locations, list(range(1501)))
        self.assertEqual(
            get.call_args_list,
            [
                call(
                    "https://example.test/locations",
                    headers={"Authorization": "Token example"},
                    timeout=(10, 120),
                ),
                call(
                    "https://example.test/locations",
                    headers={"Authorization": "Token example"},
                    params={"offset": 1000},
                    timeout=(10, 120),
                ),
            ],
        )

    @patch("ocpi_common.requests.get")
    def test_fetch_locations_rejects_incomplete_pagination(self, get):
        first_page = Mock()
        first_page.headers = {"X-Total-Count": "1501"}
        first_page.json.return_value = {"data": list(range(1000))}
        second_page = Mock()
        second_page.json.return_value = {"data": list(range(1000, 1500))}
        get.side_effect = [first_page, second_page]

        with self.assertRaisesRegex(RuntimeError, "returned 1500 locations"):
            fetch_locations(
                "https://example.test/locations",
                data_key="data",
                page_size=1000,
            )

    @patch("ocpi_common.datetime")
    @patch("ocpi_common.fetch_locations", return_value=[{"id": "site"}])
    def test_fetch_locations_with_timestamp_records_completion_time(
        self, fetch, mocked_datetime
    ):
        source_vintage = datetime(2026, 12, 22, tzinfo=timezone.utc)
        mocked_datetime.now.return_value = source_vintage

        result = fetch_locations_with_timestamp(
            "https://example.test/locations",
            headers={"Authorization": "Token example"},
            ocpi_host="example",
            data_key="data",
            page_size=1000,
        )

        self.assertEqual(result, ([{"id": "site"}], source_vintage))
        fetch.assert_called_once_with(
            "https://example.test/locations",
            headers={"Authorization": "Token example"},
            data_key="data",
            page_size=1000,
        )
        mocked_datetime.now.assert_called_once_with(timezone.utc)

    @patch("ocpi_common.datetime")
    @patch(
        "ocpi_common.fetch_locations",
        return_value=[{"id": "site-1"}, {"id": "site-1"}],
    )
    def test_fetch_locations_rejects_duplicate_ids_before_timestamp(
        self, fetch, mocked_datetime
    ):
        with self.assertRaisesRegex(
            ValueError,
            "duplicate location ID 'site-1' at entries 1 and 2",
        ):
            fetch_locations_with_timestamp(
                "https://example.test/locations",
                ocpi_host="shell",
            )

        fetch.assert_called_once_with(
            "https://example.test/locations",
            headers=None,
            data_key=None,
            page_size=None,
        )
        mocked_datetime.now.assert_not_called()

    @patch("ocpi_common.datetime")
    @patch("ocpi_common.fetch_locations", return_value=[{"name": "missing ID"}])
    def test_fetch_locations_rejects_missing_id_before_timestamp(
        self, fetch, mocked_datetime
    ):
        with self.assertRaisesRegex(
            ValueError,
            "shell API response entry 1 has no location ID",
        ):
            fetch_locations_with_timestamp(
                "https://example.test/locations",
                ocpi_host="shell",
            )

        mocked_datetime.now.assert_not_called()

    def test_overpass_request_uses_ocpi_reference_and_operator(self):
        response = make_overpass_response(200, {"elements": []})
        with patch.dict("os.environ", {"OVERPASS_CH_API_KEY": ""}):
            with patch("ocpi_common.load_env_file"):
                with patch(
                    "ocpi_common.requests.post", return_value=response
                ) as post:
                    result = fetch_uk_osm_charging_stations("Gridserve")

        query = post.call_args.kwargs["data"]["data"]
        self.assertEqual(result, {"elements": []})
        self.assertEqual(
            query,
            '\n[out:json][timeout:25];\n'
            'nwr["ref:ocpi:location"]["operator"="Gridserve"]\n'
            '   ["amenity"="charging_station"](49.8,-8.7,60.9,1.8);\n'
            'out center tags;\n',
        )
        self.assertEqual(
            post.call_args.kwargs["headers"],
            {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "User-Agent": "EVcharging-OCPI-parser/1.0",
            },
        )

    @patch("ocpi_common.requests.post")
    @patch("ocpi_common.load_env_file")
    @patch("ocpi_common.time.sleep")
    def test_overpass_request_rotates_mirrors_and_honors_retry_after(
        self, sleep, _load_env, post
    ):
        post.side_effect = [
            make_overpass_response(502),
            make_overpass_response(
                429,
                {"error": "concurrency_limit"},
                {"Retry-After": "17"},
            ),
            make_overpass_response(502),
            make_overpass_response(200, {"elements": []}),
        ]
        with patch.dict("os.environ", {"OVERPASS_CH_API_KEY": "test-key"}):
            result = fetch_uk_osm_charging_stations("Gridserve")

        self.assertEqual(result, {"elements": []})
        self.assertEqual(
            [call.args[0] for call in post.call_args_list],
            [
                "https://overpass-api.de/api/interpreter",
                "https://api.overpass.ch/v1/test-key/interpreter",
                "https://overpass.private.coffee/api/interpreter",
                "https://overpass-api.de/api/interpreter",
            ],
        )
        sleep.assert_called_once_with(17)

    @patch("ocpi_common.requests.post")
    @patch("ocpi_common.load_env_file")
    @patch("ocpi_common.time.sleep")
    def test_overpass_request_retries_five_cycles_with_backoff(
        self, sleep, _load_env, post
    ):
        post.side_effect = [make_overpass_response(502) for _ in range(15)]

        with patch.dict("os.environ", {"OVERPASS_CH_API_KEY": "test-key"}):
            with self.assertRaisesRegex(RuntimeError, "failed after 5 cycles"):
                fetch_uk_osm_charging_stations("Gridserve")

        self.assertEqual(post.call_count, 15)
        expected_cycle = [
            "https://overpass-api.de/api/interpreter",
            "https://api.overpass.ch/v1/test-key/interpreter",
            "https://overpass.private.coffee/api/interpreter",
        ]
        self.assertEqual(
            [call.args[0] for call in post.call_args_list],
            expected_cycle * 5,
        )
        self.assertEqual(
            sleep.call_args_list,
            [call(10), call(20), call(40), call(80)],
        )

    @patch("ocpi_common.requests.post")
    @patch("ocpi_common.load_env_file")
    @patch("ocpi_common.time.sleep")
    def test_overpass_request_stops_using_ch_after_quota_exceeded(
        self, sleep, _load_env, post
    ):
        post.side_effect = [
            make_overpass_response(502),
            make_overpass_response(429, {"error": "quota_exceeded"}),
            make_overpass_response(502),
            make_overpass_response(502),
            make_overpass_response(200, {"elements": []}),
        ]
        with patch.dict("os.environ", {"OVERPASS_CH_API_KEY": "test-key"}):
            result = fetch_uk_osm_charging_stations("Gridserve")

        self.assertEqual(result, {"elements": []})
        self.assertEqual(
            [call.args[0] for call in post.call_args_list],
            [
                "https://overpass-api.de/api/interpreter",
                "https://api.overpass.ch/v1/test-key/interpreter",
                "https://overpass.private.coffee/api/interpreter",
                "https://overpass-api.de/api/interpreter",
                "https://overpass.private.coffee/api/interpreter",
            ],
        )
        sleep.assert_called_once_with(10)

    @patch("ocpi_common.fetch_uk_osm_charging_stations", return_value={"elements": []})
    @patch("ocpi_common.write_json")
    def test_write_ocpi_host_outputs_preserves_all_files(
        self, write_json, _fetch_osm
    ):
        full_geojson = feature_collection(
            [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [0, 0]},
                    "properties": {
                        "ref:ocpi:location": "site-1",
                        "operator": "Example",
                        "brand": "Example",
                    },
                }
            ]
        )

        filenames = write_ocpi_host_outputs(
            "example",
            [{"id": "site-1"}],
            full_geojson,
            "20261219",
        )

        self.assertEqual(
            filenames,
            [
                "example-20261219.json",
                "example-20261219.geojson",
                "example-review-20261219.geojson",
            ],
        )
        _fetch_osm.assert_called_once_with("Example")
        self.assertEqual(
            [call.args[1] for call in write_json.call_args_list],
            [
                "example-20261219.json",
                "example-20261219.geojson",
                "example-review-20261219.geojson",
            ],
        )

    @patch("ocpi_common.fetch_uk_osm_charging_stations", return_value={"elements": []})
    @patch("ocpi_common.write_json")
    def test_write_ocpi_host_outputs_fetches_each_feature_operator(
        self, write_json, fetch_osm
    ):
        full_geojson = feature_collection(
            [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [0, 0]},
                    "properties": {
                        "ref:ocpi:location": "shell-site",
                        "operator": "Shell Recharge",
                    },
                },
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [1, 1]},
                    "properties": {
                        "ref:ocpi:location": "ubitricity-site",
                        "operator": "Ubitricity",
                    },
                },
            ]
        )

        write_ocpi_host_outputs(
            "shell",
            [],
            full_geojson,
            "20261221",
        )

        self.assertEqual(
            [call.args[0] for call in fetch_osm.call_args_list],
            ["Shell Recharge", "Ubitricity"],
        )
        self.assertEqual(write_json.call_count, 3)

    @patch.dict(
        "os.environ",
        {
            "SUPABASE_URL": "https://example.supabase.co/",
            "SUPABASE_SERVICE_ROLE_KEY": "service-role-key",
        },
    )
    @patch("ocpi_common.requests.post")
    @patch("ocpi_common.requests.delete")
    @patch("ocpi_common.write_json")
    @patch(
        "ocpi_common.fetch_uk_osm_charging_stations",
        return_value={"elements": []},
    )
    def test_write_ocpi_host_outputs_uploads_review_features(
        self, fetch_osm, write_json, delete, post
    ):
        source_vintage = datetime(2026, 12, 22, tzinfo=timezone.utc)
        feature = {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [0, 0]},
            "properties": {
                "ref:ocpi:location": "site-1",
                "operator": "Example",
            },
        }
        full_geojson = feature_collection([feature])
        response = Mock()
        post.return_value = response
        delete_response = Mock()
        delete_response.status_code = 204
        delete_response.headers = {"Content-Range": "*/2"}
        delete.return_value = delete_response
        stdout = StringIO()
        with redirect_stdout(stdout):
            filenames = write_ocpi_host_outputs(
                "example",
                [{"id": "site-1"}],
                full_geojson,
                "20261222",
                include_supabase_upload=True,
                source_vintage=source_vintage,
            )

        self.assertEqual(filenames[-1], "example-review-20261222.geojson")
        self.assertIn("fetched_locations=1", stdout.getvalue())
        self.assertIn("geojson_features=1", stdout.getvalue())
        self.assertIn("review_features=1", stdout.getvalue())
        self.assertIn("supabase_rows_uploaded=1", stdout.getvalue())
        self.assertIn("supabase_old_rows_deleted=2", stdout.getvalue())
        self.assertIn("source_vintage=2026-12-22T00:00:00+00:00", stdout.getvalue())
        self.assertEqual(
            post.call_args.args[0],
            "https://example.supabase.co/rest/v1/station_tasks",
        )
        self.assertEqual(
            post.call_args.kwargs["json"],
            [
                {
                    "source_vintage": "2026-12-22T00:00:00+00:00",
                    "ocpi_host": "example",
                    "location_ref": "site-1",
                    "feature": feature,
                }
            ],
        )
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"],
            "Bearer service-role-key",
        )
        response.raise_for_status.assert_called_once_with()
        delete.assert_called_once()
        delete_response.raise_for_status.assert_called_once_with()
        self.assertEqual(
            delete.call_args.kwargs["params"]["source_vintage"],
            "lt.2026-12-22T00:00:00+00:00",
        )
        self.assertEqual(
            delete.call_args.kwargs["params"]["status"],
            "in.(pending,claimed,superseded)",
        )
        self.assertIn(
            "claimed_at.lt.",
            delete.call_args.kwargs["params"]["or"],
        )
        self.assertEqual(write_json.call_args_list[-1].args[1], filenames[-1])

    @patch.dict(
        "os.environ",
        {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": "service-role-key",
        },
    )
    @patch("ocpi_common.requests.post")
    @patch("ocpi_common.requests.delete")
    @patch("ocpi_common.write_json")
    @patch(
        "ocpi_common.fetch_uk_osm_charging_stations",
        return_value={"elements": []},
    )
    def test_write_ocpi_host_outputs_propagates_database_conflicts(
        self, fetch_osm, write_json, delete, post
    ):
        response = Mock()
        response.raise_for_status.side_effect = RuntimeError("duplicate vintage")
        post.return_value = response
        full_geojson = feature_collection(
            [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [0, 0]},
                    "properties": {
                        "ref:ocpi:location": "site-1",
                        "operator": "Example",
                    },
                }
            ]
        )

        with self.assertRaisesRegex(RuntimeError, "duplicate vintage"):
            write_ocpi_host_outputs(
                "example",
                [{"id": "site-1"}],
                full_geojson,
                "20261222",
                include_supabase_upload=True,
                source_vintage=datetime(2026, 12, 22, tzinfo=timezone.utc),
            )

        post.assert_called_once()
        delete.assert_not_called()

    @patch.dict(
        "os.environ",
        {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": "service-role-key",
        },
    )
    @patch("ocpi_common.requests.delete")
    @patch("ocpi_common.requests.post")
    @patch("ocpi_common.write_json")
    def test_empty_review_snapshot_cleans_up_without_empty_insert(
        self, write_json, post, delete
    ):
        delete_response = Mock()
        delete_response.status_code = 204
        delete_response.headers = {"Content-Range": "*/0"}
        delete.return_value = delete_response

        write_ocpi_host_outputs(
            "example",
            [{"id": "site-1"}],
            feature_collection([]),
            "20261222",
            include_supabase_upload=True,
            source_vintage=datetime(2026, 12, 22, tzinfo=timezone.utc),
        )

        post.assert_not_called()
        delete.assert_called_once()

    @patch.dict(
        "os.environ",
        {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": "service-role-key",
        },
    )
    @patch("ocpi_common.requests.delete")
    @patch("ocpi_common.requests.post")
    @patch("ocpi_common.write_json")
    def test_empty_source_snapshot_skips_upload_and_cleanup(
        self, write_json, post, delete
    ):
        write_ocpi_host_outputs(
            "example",
            [],
            feature_collection([]),
            "20261222",
            include_supabase_upload=True,
            source_vintage=datetime(2026, 12, 22, tzinfo=timezone.utc),
        )

        post.assert_not_called()
        delete.assert_not_called()

    @patch.dict(
        "os.environ",
        {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": "service-role-key",
        },
    )
    @patch("ocpi_common.time.sleep")
    @patch("ocpi_common.requests.delete")
    def test_supabase_cleanup_retries_transient_delete_failure(
        self, delete, sleep
    ):
        unavailable = Mock(status_code=503, headers={})
        success = Mock(status_code=204, headers={"Content-Range": "*/4"})
        delete.side_effect = [unavailable, success]

        deleted_count = delete_old_station_tasks(
            "example",
            datetime(2026, 12, 22, tzinfo=timezone.utc),
        )

        self.assertEqual(deleted_count, 4)
        self.assertEqual(delete.call_count, 2)
        sleep.assert_called_once_with(2)
        self.assertEqual(
            delete.call_args_list[0].kwargs["params"],
            delete.call_args_list[1].kwargs["params"],
        )
        self.assertEqual(
            delete.call_args_list[0].kwargs["params"]["ocpi_host"],
            "eq.example",
        )

    @patch("ocpi_common.requests.post")
    @patch("ocpi_common.write_json")
    @patch(
        "ocpi_common.fetch_uk_osm_charging_stations",
        side_effect=RuntimeError("Overpass failed"),
    )
    def test_write_ocpi_host_outputs_does_not_upload_after_overpass_failure(
        self, fetch_osm, write_json, post
    ):
        full_geojson = feature_collection(
            [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [0, 0]},
                    "properties": {
                        "ref:ocpi:location": "site-1",
                        "operator": "Example",
                    },
                }
            ]
        )

        with self.assertRaisesRegex(RuntimeError, "Overpass failed"):
            write_ocpi_host_outputs(
                "example",
                [],
                full_geojson,
                "20261222",
                include_supabase_upload=True,
                source_vintage=datetime(2026, 12, 22, tzinfo=timezone.utc),
            )

        post.assert_not_called()

    @patch("ocpi_common.requests.post")
    @patch(
        "ocpi_common.write_json",
        side_effect=[None, None, OSError("Could not write review GeoJSON")],
    )
    @patch(
        "ocpi_common.fetch_uk_osm_charging_stations",
        return_value={"elements": []},
    )
    def test_write_ocpi_host_outputs_does_not_upload_if_review_file_write_fails(
        self, fetch_osm, write_json, post
    ):
        full_geojson = feature_collection(
            [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [0, 0]},
                    "properties": {
                        "ref:ocpi:location": "site-1",
                        "operator": "Example",
                    },
                }
            ]
        )

        with self.assertRaisesRegex(OSError, "Could not write review GeoJSON"):
            write_ocpi_host_outputs(
                "example",
                [],
                full_geojson,
                "20261222",
                include_supabase_upload=True,
                source_vintage=datetime(2026, 12, 22, tzinfo=timezone.utc),
            )

        post.assert_not_called()

    @patch("ocpi_common.fetch_uk_osm_charging_stations")
    @patch("ocpi_common.write_json")
    def test_write_ocpi_host_outputs_can_write_locations_only(
        self, write_json, fetch_osm
    ):
        filenames = write_ocpi_host_outputs(
            "example",
            [{"id": "site-1"}],
            feature_collection([]),
            "20261219",
            include_full_geojson=False,
        )

        self.assertEqual(filenames, ["example-20261219.json"])
        self.assertEqual(
            write_json.call_args_list,
            [call([{"id": "site-1"}], "example-20261219.json")],
        )
        fetch_osm.assert_not_called()

    @patch("ocpi_common.fetch_uk_osm_charging_stations")
    @patch("ocpi_common.write_json")
    @patch("ocpi_common.requests.post")
    def test_write_ocpi_host_outputs_can_skip_review(
        self, post, write_json, fetch_osm
    ):
        filenames = write_ocpi_host_outputs(
            "example",
            [{"id": "site-1"}],
            feature_collection([]),
            "20261219",
            include_review=False,
            include_supabase_upload=True,
            source_vintage=datetime(2026, 12, 22, tzinfo=timezone.utc),
        )

        self.assertEqual(
            filenames,
            ["example-20261219.json", "example-20261219.geojson"],
        )
        self.assertEqual(
            [call.args[1] for call in write_json.call_args_list],
            ["example-20261219.json", "example-20261219.geojson"],
        )
        fetch_osm.assert_not_called()
        post.assert_not_called()

    def test_comparison_returns_only_missing_or_different_features(self):
        expected_features = [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [0, 0]},
                "properties": {
                    "ref:ocpi:location": "matched",
                    "amenity": "charging_station",
                    "brand": "Example",
                    "operator": "Example",
                },
            },
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [1, 1]},
                "properties": {
                    "ref:ocpi:location": "different",
                    "amenity": "charging_station",
                    "brand": "Example",
                    "operator": "Example",
                },
            },
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [2, 2]},
                "properties": {
                    "ref:ocpi:location": "missing",
                    "amenity": "charging_station",
                    "brand": "Example",
                    "operator": "Example",
                },
            },
        ]
        osm_data = {
            "elements": [
                {
                    "type": "node",
                    "id": 10,
                    "tags": {
                        "ref": "not-the-ocpi-ref",
                        "ref:ocpi:location": "matched",
                        "amenity": "charging_station",
                        "brand": "Example",
                        "operator": "Example",
                    },
                },
                {
                    "type": "way",
                    "id": 20,
                    "tags": {
                        "ref:ocpi:location": "different",
                        "amenity": "charging_station",
                        "brand": "Other",
                        "operator": "Example",
                    },
                },
            ]
        }

        review = compare_with_osm(
            feature_collection(expected_features),
            osm_data,
        )

        self.assertEqual(
            [
                feature["properties"]["ref:ocpi:location"]
                for feature in review["features"]
            ],
            ["different", "missing"],
        )
        self.assertEqual(review["features"], expected_features[1:])
        self.assertNotIn("comparison", review["features"][0]["properties"])

    def test_geniepoint_has_operator_and_ocpi_reference_tags(self):
        genie_feature = parse_geniepoint([make_site()])["features"][0]

        self.assertEqual(genie_feature["properties"]["brand:wikidata"], "Q111363966")
        self.assertEqual(genie_feature["properties"]["operator"], "GeniePoint")
        self.assertEqual(
            genie_feature["properties"]["ref:ocpi:location"],
            "site-1",
        )

    def test_motorfuelgroup_adds_requested_osm_tags(self):
        feature = parse_motorfuelgroup([make_site()])["features"][0]

        self.assertEqual(feature["properties"]["brand"], "MFG EV Power")
        self.assertEqual(feature["properties"]["operator"], "MFG EV Power")
        self.assertEqual(feature["properties"]["operator:wikidata"], "Q107271358")
        self.assertEqual(feature["properties"]["ref_name:ocpi:location"], "Test site")
        self.assertEqual(feature["properties"]["ref:ocpi:location"], "site-1")

    def test_communityshell_keeps_operator_tags_when_parser_is_enabled(self):
        try:
            from parse_communityshell import parse_locations
        except ImportError:
            self.skipTest(
                "CommunityShell parser is disabled while its API key is unavailable"
            )

        community_site = make_site()
        community_site["operator"] = {"name": "Shell Recharge"}
        shell_feature = parse_locations([community_site])["features"][0]

        self.assertEqual(shell_feature["properties"]["operator:wikidata"], "Q105883058")
        self.assertEqual(
            shell_feature["properties"]["brand"], "Community by Shell Recharge"
        )

    def test_shell_parser_preserves_operator_tags_and_filters_sites(self):
        shell_site = make_site(power=50_000)
        shell_site["operator"] = {"name": "Shell Recharge"}

        ubitricity_site = make_site(name="Ubitricity site")
        ubitricity_site["id"] = "site-2"
        ubitricity_site["operator"] = {"name": "Ubitricity"}

        low_power_site = make_site(power=49_000)
        low_power_site["operator"] = {"name": "Shell Recharge"}

        unpublished_site = make_site()
        unpublished_site["publish"] = False
        unpublished_site["operator"] = {"name": "Shell Recharge"}

        features = parse_shell(
            [shell_site, ubitricity_site, low_power_site, unpublished_site]
        )["features"]
        features_by_ref = {
            feature["properties"]["ref:ocpi:location"]: feature
            for feature in features
        }

        self.assertEqual(set(features_by_ref), {"site-1", "site-2"})
        self.assertEqual(
            features_by_ref["site-1"]["properties"]["brand"],
            "Shell Recharge",
        )
        self.assertEqual(
            features_by_ref["site-1"]["properties"]["operator:wikidata"],
            "Q105883058",
        )
        self.assertEqual(
            features_by_ref["site-2"]["properties"]["operator:wikidata"],
            "Q113699692",
        )
        self.assertEqual(
            features_by_ref["site-1"]["properties"]["socket:type2_combo:output"],
            "50 kW",
        )

    def test_gridserve_sets_ocpi_reference_tags(self):
        site = make_site()
        feature = parse_gridserve([site])["features"][0]

        self.assertEqual(feature["properties"]["ref:ocpi:location"], site["id"])
        self.assertEqual(
            feature["properties"]["ref_name:ocpi:location"],
            site["name"],
        )

    def test_gridserve_preserves_prefixed_name_and_all_power_levels(self):
        site = make_site(name="GRD- Example Electric Forecourt", power=22_000)
        site.update({"city": "Example", "postal_code": "AB1 2CD"})

        feature = parse_gridserve([site])["features"][0]

        self.assertEqual(
            feature["properties"]["ref_name:ocpi:location"],
            "GRD- Example Electric Forecourt",
        )
        self.assertEqual(
            feature["properties"]["name"],
            "Gridserve GRD- Example Electric Forecourt",
        )
        self.assertEqual(feature["properties"]["socket:type2_combo:output"], "22 kW")


if __name__ == "__main__":
    unittest.main()
