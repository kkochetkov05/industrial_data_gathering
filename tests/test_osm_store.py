import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from industry_store import Store
from industry_store.package_osm import EVIDENCE, RECORDS, build_package
from test_package_osm import qualified_row


class OsmStoreTest(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)
        self.project = self.root / "Рабочая копия"
        self.project.mkdir()
        self.store = Store(self.project)

    def package(self, *rows):
        source = self.root / "qualified.jsonl"
        source.write_bytes(b"\r\n".join(json.dumps(row).encode("utf-8") for row in rows))
        archive = build_package(source, self.root)
        source.unlink()
        return archive

    def test_filters_repeat_and_evidence_after_relocation(self):
        first = qualified_row(12)
        other = qualified_row(13)
        other["qualification"]["role"] = "industrial_building_context"
        path = self.package(first, other)
        full = self.store.import_osm(path)
        repeat = self.store.import_osm(path)
        self.assertEqual(self.store.run(full)["added"], 2)
        self.assertEqual(self.store.run(repeat)["added"], 0)
        self.assertEqual(len(self.store.records(repeat)), 2)
        for filters, expected in (
            ({"kind": "building"}, ["node/13"]),
            ({"role": "production_site_candidate"}, ["node/12"]),
            ({"site_candidate": True}, ["node/12"]),
            ({"site_candidate": False}, ["node/13"]),
            ({"kind": "building", "site_candidate": True}, []),
        ):
            with self.subTest(filters=filters):
                run = self.store.import_osm(path, **filters)
                self.assertEqual(self.store.run(run)["received"], 2)
                self.assertEqual(self.store.run(run)["selected"], len(expected))
                self.assertEqual([r["source_key"] for r in self.store.records(run)], expected)

        # A reordered slice reuses the version and saves the new evidence line with its own run.
        reordered_path = self.package(other, first)
        reordered = self.store.import_osm(reordered_path)
        self.assertEqual(self.store.run(reordered)["added"], 0)
        reordered_path.unlink()
        moved = self.project.rename(self.root / "Перенос")
        store = Store(moved)
        self.assertEqual(len(store.records()), 2)
        original, _ = store.records(full)
        self.assertEqual(original["source_version"], "3")
        self.assertEqual(original["source_id"], "SRC-OSM")
        self.assertEqual(original["geometry"], first["geometry"])
        self.assertEqual(json.loads(original["raw_json"])["tags"], first["tags"])
        self.assertEqual(store.detail(original["version"], full)["evidence_line"], 1)
        self.assertEqual(store.detail(original["version"], reordered)["evidence_line"], 2)
        self.assertEqual(store.evidence_line(original["version"], full),
                         json.dumps(first).encode("utf-8") + b"\r\n")
        self.assertEqual(store.evidence_line(original["version"], reordered),
                         json.dumps(first).encode("utf-8"))

    def test_failed_packages_preserve_existing_versions_and_observations(self):
        path = self.package(qualified_row(12))
        good = self.store.import_osm(path)
        old = self.store.records(good)
        outside = qualified_row(14)
        outside["qualification"]["role"] = "industrial_building_context"
        path = self.package(qualified_row(13), outside)
        with ZipFile(path) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        manifest = json.loads(files["manifest.json"])
        first, last = map(json.loads, files[RECORDS].splitlines())
        last["source_version"] = "4"
        corrupt_rows = b"\n".join(json.dumps(row).encode() for row in (first, last))
        manifest["files"][RECORDS] = {
            "bytes": len(corrupt_rows), "sha256": hashlib.sha256(corrupt_rows).hexdigest(),
        }
        cases = [
            ({RECORDS: corrupt_rows, "manifest.json": json.dumps(manifest)}, "Строка 2"),
            ({EVIDENCE: files[EVIDENCE].replace(b"node/14", b"node/15")}, "SHA-256"),
            ({"../outside": b"data"}, "состав файлов"),
        ]
        for changed, error in cases:
            with self.subTest(error=error):
                with ZipFile(path, "w") as archive:
                    for name, payload in (files | changed).items():
                        archive.writestr(name, payload)
                run = self.store.import_osm(path, site_candidate=True)
                self.assertEqual(self.store.run(run)["state"], "failed")
                self.assertIn(error, self.store.run(run)["error"])
                self.assertEqual(self.store.records(run), [])
                self.assertEqual(self.store.records(), old)
                with self.store.db() as db:
                    for table in ("versions", "observations", "observation_lines"):
                        self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 1)

    def test_archived_source_is_outside_application_scope(self):
        with self.store.db() as db:
            db.execute("INSERT INTO sources VALUES ('ARCHIVED','Archived input')")
            db.execute("INSERT INTO runs(id,source,started,state,phase,selection) "
                       "VALUES ('old','ARCHIVED','','completed','','')")
            db.execute("INSERT INTO versions VALUES (9000,'ARCHIVED','old','digest','{}')")
            db.execute("INSERT INTO observations VALUES ('old',9000,'','','','')")
            db.execute("INSERT INTO current_records VALUES ('ARCHIVED','old',9000,'old','')")
        self.assertIsNone(self.store.run("old"))
        self.assertIsNone(self.store.detail(9000, "old"))
        self.assertIsNone(self.store.map_geometry(9000, "old"))
        self.assertEqual(self.store.records("old"), [])
        self.assertEqual(self.store.analytics(None), ([], None))
        self.assertNotIn("ARCHIVED", {card["id"] for card in self.store.sources()})
        osm_run = self.store.import_osm(self.package(qualified_row(12)))
        self.assertEqual(self.store.run(osm_run)["state"], "completed")
        self.assertEqual(len(self.store.records()), 1)
