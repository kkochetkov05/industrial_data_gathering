import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from industry_store import Store
from industry_store.package_osm import build_package
from industry_web.app import create_app
from test_package_osm import qualified_row


class OsmWebTest(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)
        self.store = Store(self.root)
        self.client = create_app(self.root).test_client()

    def load_osm(self, count):
        source = self.root / "qualified.jsonl"
        rows = [qualified_row(key) for key in range(100, 100 + count)]
        for row in rows[1:]:
            row["qualification"]["role"] = "industrial_building_context"
        lines = [json.dumps(row).encode("utf-8") + b"\r\n" for row in rows]
        source.write_bytes(b"".join(lines))
        return build_package(source, self.root), lines

    def test_paged_overview_compact_map_and_exact_observation(self):
        package, lines = self.load_osm(53)
        full = self.store.import_osm(package)
        filtered = self.store.import_osm(package, site_candidate=True)
        page1 = self.client.get("/", query_string={"run": full})
        page2 = self.client.get("/", query_string={"run": full, "page": 2})
        self.assertIn(b'id="total">53</b>', page1.data)
        self.assertIn(b'id="total">53</b>', page2.data)
        self.assertEqual(page1.data.count(b"<tr>") - 1, 50)
        self.assertEqual(page2.data.count(b"<tr>") - 1, 3)
        self.assertIn(f'/?run={full}&amp;page=2'.encode(), page1.data)
        self.assertIn(b"node/150", page2.data)
        self.assertNotIn(b"node/149", page2.data)
        self.assertNotIn(b"raw_json", page1.data)
        self.assertNotIn(b'"coordinates"', page1.data)
        self.assertEqual(self.client.get("/?page=3").status_code, 404)

        points = self.client.get("/api/map", query_string={"run": full}).json
        self.assertEqual(len(points), 53)
        self.assertTrue(all(len(p) == 4 and p[1] == full for p in points))
        version = self.store.records(full)[0]["version"]
        selected = self.client.get("/api/map", query_string={"run": filtered}).json
        self.assertEqual(selected, [[version, filtered, 56.1, 51.2]])
        self.assertIn(b'id="total">1</b>', self.client.get(f"/?run={filtered}").data)
        self.assertEqual(self.client.get(f"/api/map/{version}?run={full}").json["geometry"],
                         qualified_row(100)["geometry"])
        self.assertEqual(self.client.get(f"/api/map/{version}?run=unknown").status_code, 404)
        detail = self.client.get(f"/record/{version}?run={filtered}")
        self.assertIn(b"OpenStreetMap (OSM)", detail.data)
        self.assertIn("Исходные теги".encode(), detail.data)
        self.assertIn("Завод".encode(), detail.data)
        proof = self.client.get(f"/evidence/{version}?run={filtered}")
        self.assertEqual(proof.mimetype, "text/plain")
        self.assertEqual(proof.data, lines[0])

    def test_empty_successful_selection(self):
        package, _ = self.load_osm(1)
        self.store.import_osm(package)
        empty = self.store.import_osm(package, site_candidate=False)
        overview = self.client.get("/")
        self.assertIn(b'id="total">1</b>', overview.data)
        self.assertIn(b'id="mapped">1</b>', overview.data)
        self.assertIn(b"OpenStreetMap (OSM)", overview.data)
        self.assertEqual(len(self.client.get("/api/map").json), 1)
        self.assertIn(b'id="total">0</b>', self.client.get(f"/?run={empty}").data)
        self.assertEqual(self.client.get(f"/api/map?run={empty}").json, [])

    def test_overview_filters_and_local_basemap(self):
        response = self.client.get("/", query_string={"source": ["SRC-OSM", "SRC-005"]})
        self.assertEqual(response.data.count(b'name="overview-filter-picker"'), 4)
        self.assertIn(b'name="source" value="SRC-OSM" checked', response.data)
        self.assertIn(b'name="source" value="SRC-005" checked', response.data)
        with self.client.get("/static/basemap.geojson") as response:
            self.assertEqual(response.status_code, 200)
            features = json.loads(response.data)["features"]
        kinds = {feature["properties"]["kind"] for feature in features}
        self.assertEqual(kinds, {"road", "river", "city", "town", "village"})
        self.assertTrue(any(f["properties"].get("name") == "Оренбург" for f in features))
