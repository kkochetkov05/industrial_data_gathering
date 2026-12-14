import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile


ACQUIRED_AT = "2026-10-19T22:58:52Z"


def qualified_row(osm_id):
    key = f"node/{osm_id}"
    point = {"type": "Point", "coordinates": [56.1, 51.2]}
    return {
        "osm_type": "node", "osm_id": osm_id, "osm_key": key, "version": 3,
        "tags": {"name": "Завод"}, "numeric_context_tags": {},
        "geometry": point, "display_point": point,
        "source": {
            "catalog_id": "SRC-OSM", "locator": f"{key}@3",
            "url": f"https://www.openstreetmap.org/{key}",
            "retrieved_at": ACQUIRED_AT,
            "data_until": "2026-10-18T20:25:06Z", "fact_period": None,
        },
        "qualification": {"role": "production_site_candidate"},
    }


class OsmPackageTest(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)
        self.project = self.root / "Отдельный проект"
        self.source = self.root / "Сохранённый срез.jsonl"
        self.package = self.project / "var/packages/SRC-OSM.zip"
        self.first = json.dumps(qualified_row(12), ensure_ascii=False).encode("utf-8")
        self.second = json.dumps(qualified_row(13)).encode("utf-8")

    def build(self, input_bytes):
        self.source.write_bytes(input_bytes)
        return subprocess.run(
            [sys.executable, "-I", "-m", "industry_store.package_osm",
             "--project-dir", str(self.project), str(self.source)],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_zip_contains_hashes_and_exact_evidence_without_input(self):
        original = self.first + b"\r\n" + self.second
        outcome = self.build(original)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertEqual(Path(outcome.stdout.strip()), self.package)
        self.source.unlink()
        evidence = "evidence/objects-qualified.jsonl"
        with ZipFile(self.package) as archive:
            self.assertCountEqual(archive.namelist(), ["manifest.json", "records.jsonl", evidence])
            manifest = json.loads(archive.read("manifest.json"))
            files = {}
            for name in ("records.jsonl", evidence):
                payload = archive.read(name)
                files[name] = {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
            self.assertEqual(manifest, {
                "format": 1, "source": "SRC-OSM", "normalizer": "portable-osm-1",
                "acquired_at": ACQUIRED_AT, "record_count": 2, "files": files,
            })
            embedded = archive.read(evidence)
            self.assertEqual(embedded, original)
            records = archive.read("records.jsonl").splitlines()
            self.assertEqual(len(records), 2)
            for line, text in enumerate(records, 1):
                record = json.loads(text)
                self.assertEqual(record["evidence_path"], evidence)
                self.assertEqual(record["evidence_line"], line)
                raw = json.loads(embedded.splitlines()[record["evidence_line"] - 1])
                self.assertEqual(record["source_key"], raw["osm_key"])
                self.assertEqual(record["source_version"], str(raw["version"]))
                self.assertEqual(record["data_until"], raw["source"]["data_until"])
                self.assertEqual(json.loads(record["raw_json"])["tags"], raw["tags"])
                self.assertEqual(json.loads(record["geometry_json"]), raw["geometry"])

    def test_error_on_last_line_leaves_no_package(self):
        outcome = self.build(self.first + b"\n{")
        self.assertNotEqual(outcome.returncode, 0)
        self.assertIn("Строка 2:", outcome.stderr)
        self.assertIn("Expecting property name", outcome.stderr)
        self.assertEqual(list((self.project / "var").iterdir()), [])

    def test_duplicate_key_preserves_previous_package(self):
        outcome = self.build(self.first)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        success = self.package.read_bytes()
        duplicate = qualified_row(12)
        duplicate["version"] = 4
        duplicate["source"]["locator"] = "node/12@4"
        outcome = self.build(self.first + b"\n" + json.dumps(duplicate).encode())
        self.assertNotEqual(outcome.returncode, 0)
        self.assertIn("Строка 2: Повторный ключ OSM node/12", outcome.stderr)
        self.assertEqual(self.package.read_bytes(), success)
        self.assertEqual(list((self.project / "var").iterdir()), [self.package.parent])
        self.assertEqual(list(self.package.parent.iterdir()), [self.package])
