import copy
import hashlib
import json
import unittest

from industry_store.import_osm import normalize


class OsmNormalizationTest(unittest.TestCase):
    def setUp(self):
        self.row = {
            "osm_type": "node", "osm_id": 12, "osm_key": "node/12", "version": 3,
            "tags": {"name": "Завод", "power": "generator", "capacity": "12?",
                     "addr:street": "Заводская", "operator": "Оператор", "product": "Детали"},
            "numeric_context_tags": {"capacity": "12?"},
            "geometry": {"type": "Point", "coordinates": [56.1, 51.2]},
            "display_point": {"type": "Point", "coordinates": [56.1, 51.2]},
            "source": {
                "catalog_id": "SRC-OSM", "locator": "node/12@3",
                "url": "https://www.openstreetmap.org/node/12",
                "retrieved_at": "2026-10-19T22:58:52+00:00",
                "data_until": "2026-10-18T20:25:06Z", "fact_period": None,
                "input": "archive/original.osm.pbf",
            },
            "qualification": {"role": "energy_installation_context"},
            "qualification_input": {"path": "archive/original.jsonl", "jsonl_line": 17},
        }

    def test_point_and_provenance(self):
        original = copy.deepcopy(self.row)
        result = normalize(self.row, 23)
        self.assertEqual(self.row, original)
        self.assertEqual(result["source_id"], "SRC-OSM")
        self.assertEqual(result["source_key"], "node/12")
        self.assertEqual(result["source_version"], "3")
        self.assertEqual(result["source_locator"], "node/12@3")
        self.assertEqual(result["source_url"], original["source"]["url"])
        self.assertEqual(result["acquired_at"], original["source"]["retrieved_at"])
        self.assertEqual(result["evidence_line"], 23)
        self.assertNotIn("evidence_path", result)
        self.assertEqual(result["role"], "energy_installation_context")
        self.assertEqual(result["entity_kind"], "installation")
        self.assertEqual(result["site_candidate"], 0)
        self.assertIsNone(result["fact_period"])
        self.assertEqual(json.loads(result["geometry_json"]), original["geometry"])
        del original["source"]["input"], original["qualification_input"]["path"]
        self.assertEqual(json.loads(result["raw_json"]), original)
        self.assertEqual(result["content_sha256"], hashlib.sha256(result["raw_json"].encode()).hexdigest())

        claims = {r["property"]: r for r in json.loads(result["claims_json"])}
        for tag, semantic in {
            "capacity": "numeric_context_unclassified", "addr:street": "address_unclassified",
            "operator": "operator_unverified", "product": "product_tag_unverified",
        }.items():
            claim = claims[f"osm:{tag}"]
            self.assertEqual(claim["semantic_type"], semantic)
            self.assertEqual(claim["raw_value"], original["tags"][tag])
            self.assertEqual(claim["evidence"], f"node/12@3/tags/{tag}")
            self.assertIsNone(claim["unit"])
            self.assertIsNone(claim["fact_period"])

    def test_multipolygon_preserves_parts_hole_and_separate_display_point(self):
        outer = [[55, 51], [57, 51], [57, 53], [55, 53], [55, 51]]
        hole = [[56.5, 52], [56.5, 52.5], [56.8, 52.5], [56.5, 52]]
        second = [[58, 52], [59, 52], [59, 53], [58, 52]]
        geometry = {"type": "MultiPolygon", "coordinates": [[outer, hole], [second]]}
        self.row.update(osm_type="relation", osm_key="relation/12", geometry=geometry)
        self.row["source"].update(locator="relation/12@3", url="https://www.openstreetmap.org/relation/12")
        self.row["qualification"]["role"] = "production_site_candidate"
        result = normalize(self.row, 1)
        self.assertEqual(json.loads(result["geometry_json"]), geometry)
        self.assertEqual((result["longitude"], result["latitude"]), (56.1, 51.2))
        self.assertEqual(result["entity_kind"], "site_candidate")
        self.assertEqual(result["site_candidate"], 1)

    def test_invalid_identity_locator_and_tags(self):
        for field, value, message in (
            ("osm_id", True, "identity"), ("version", 0, "version"),
            ("osm_key", "way/12", "key"), ("tags", {"capacity": 12}, "tags"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, message):
                normalize({**self.row, field: value}, 1)
        self.row["source"]["locator"] = "node/12@2"
        with self.assertRaisesRegex(ValueError, "locator"):
            normalize(self.row, 1)

    def test_invalid_geometry(self):
        for geometry in (
            None, {"type": "Point", "coordinates": [True, 51]},
            {"type": "Point", "coordinates": [181, 51]},
            {"type": "Point", "coordinates": [56, float("nan")]},
            {"type": "MultiPolygon", "coordinates": []},
            {"type": "MultiPolygon", "coordinates": [[[[55, 51], [56, 51], [56, 52], [55, 52]]]]},
        ):
            with self.subTest(geometry=geometry), self.assertRaisesRegex(ValueError, "geometry"):
                normalize({**self.row, "geometry": geometry}, 1)
        self.row["display_point"]["coordinates"] = [56, 91]
        with self.assertRaisesRegex(ValueError, "display point"):
            normalize(self.row, 1)
