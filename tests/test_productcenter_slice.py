import json
import tempfile
import unittest
from pathlib import Path

from industry_store import Store
from industry_store.package_sources import jsonl_bytes, write_slice
from industry_store.source_slices import EXTRACT, metadata

SOURCE = "SRC-002"
DATE = "2026-11-11"
YANDEX = "https://api-maps.yandex.ru/2.1/"


def card(producer, loader, raw_point, coordinates):
    url = f"https://productcenter.ru/producers/{producer}/test"
    marker = f'geometry: {{type: "Point", coordinates: [{", ".join(raw_point)}]}}'
    html = f'<script src="{loader}"></script><script>{marker}</script>'.encode()
    digest = metadata(html)["sha256"]
    proof = dict(listing=dict(producer_id=producer, url=url),
                 detail=dict(map_point_yandex_raw=raw_point), detail_response=dict(sha256=digest))
    payload = json.dumps(proof, sort_keys=True, separators=(",", ":"))
    original = f"evidence/{digest}.html"
    geometry = None if coordinates is None else dict(type="Point", coordinates=coordinates)
    lon, lat = coordinates if coordinates is not None else (None, None)
    row = dict(source_id=SOURCE, source_key=f"producer:{producer}", normalizer="common-productcenter-1",
               region_code="RU-ORE", site_candidate=0, source_locator=f"producer/{producer}",
               acquired_at=DATE, raw_json=payload, content_sha256=metadata(payload.encode())["sha256"],
               geometry_json=json.dumps(geometry), longitude=lon, latitude=lat, originals=[original],
               evidence_line=1, evidence_path=EXTRACT, entity_kind="catalog_entry",
               display_name=producer, source_url=url, claims_json="[]")
    return row, proof, original, html


class ProductCenterSliceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root)

    def test_changed_normalized_coordinates_roll_back_the_whole_package(self):
        first, first_proof, first_file, first_html = card("1", YANDEX, ["50", "58"], [58, 50])
        second, second_proof, second_file, second_html = card(
            "24194", YANDEX, ["51.036351", "59.891156"], [59.891156, 51.036351])
        second["evidence_line"] = 2
        evidence = {first_file: first_html, second_file: second_html,
                    EXTRACT: jsonl_bytes([first_proof, second_proof])}
        for name, coordinates in [("changed", [0, 0]), ("removed", None)]:
            with self.subTest(name=name):
                point = None if coordinates is None else dict(type="Point", coordinates=coordinates)
                lon, lat = coordinates if coordinates is not None else (None, None)
                modified = dict(second, longitude=lon, latitude=lat, geometry_json=json.dumps(point))
                archive = self.root / f"{name}.zip"
                write_slice(archive, SOURCE, [first, modified], evidence, DATE)
                run = self.store.import_slice(SOURCE, archive)
                state = self.store.run(run)
                self.assertEqual(state["state"], "failed")
                self.assertIn("Координаты ProductCenter", state["error"])
                self.assertEqual(state["progress"]["processed"], 1)
                self.assertEqual(self.store.records(run), [])
                self.assertEqual(self.store.records(), [])
                with self.store.db() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM versions").fetchone()[0], 0)

    def test_axis_override_and_absence_when_loader_order_conflicts(self):
        scenarios = [
            ("1", YANDEX + "?coordorder=longlat", ["59", "51"], [59, 51]),
            ("2", YANDEX + "?coordorder=latlong&coordorder=longlat", ["51", "59"], None),
        ]
        for producer, loader, raw_point, coordinates in scenarios:
            with self.subTest(producer=producer):
                row, proof, original, html = card(producer, loader, raw_point, coordinates)
                archive = self.root / f"{producer}.zip"
                write_slice(archive, SOURCE, [row], {original: html, EXTRACT: jsonl_bytes([proof])}, DATE)
                run = self.store.import_slice(SOURCE, archive)
                self.assertEqual(self.store.run(run)["state"], "completed")
                geometry = self.store.records(run)[0]["geometry"]
                self.assertEqual(geometry, None if coordinates is None else dict(type="Point", coordinates=coordinates))
        row, proof, original, html = card("3", "https://example.test/map", ["51", "59"], [59, 51])
        forged = self.root / "invented.zip"
        write_slice(forged, SOURCE, [row], {original: html, EXTRACT: jsonl_bytes([proof])}, DATE)
        run = self.store.import_slice(SOURCE, forged)
        self.assertIn("Координаты ProductCenter", self.store.run(run)["error"])
        self.assertEqual(self.store.records(run), [])
