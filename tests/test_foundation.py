import json
import tempfile
import unittest
from pathlib import Path

from industry_store import Busy, Store
from industry_store.package_osm import build_package
from industry_web.app import create_app
from test_package_osm import qualified_row


class Foundation(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "Проект с пробелами"
        self.root.mkdir()
        self.store = Store(self.root)

    def load(self, day, name):
        row = qualified_row(12)
        row["source"]["retrieved_at"] = f"2026-10-{day:02d}T00:00:00Z"
        row["tags"]["name"] = name
        source = self.root / "qualified.jsonl"
        source.write_text(json.dumps(row), encoding="utf-8")
        return self.store.import_osm(build_package(source, self.root))

    def test_observation_order_and_idempotent_repeat(self):
        self.load(20, "A")
        latest = self.load(22, "B")
        self.load(21, "A")
        self.assertEqual(self.store.records()[0]["name"], "B")
        again = self.load(23, "A")
        self.assertEqual(self.store.records()[0]["version"], self.store.records(again)[0]["version"])
        self.assertEqual(self.store.run(self.load(23, "A"))["added"], 0)
        self.assertEqual(self.store.records(latest)[0]["name"], "B")

    def test_conflicting_observations(self):
        first = self.load(20, "A")
        self.load(20, "B")
        row = self.store.records()[0]
        self.assertEqual(row["name"], "A")
        self.assertTrue(self.store.detail(row["version"], first)["ambiguous"])

    def test_busy_and_interruption(self):
        lock = self.store._lock()
        try:
            with self.store.db() as db:
                db.execute("INSERT INTO runs(id,source,started,state,phase,selection) "
                           "VALUES ('old','SRC-OSM','','running','','')")
            with self.assertRaises(Busy):
                self.load(20, "A")
            self.assertEqual(Store(self.root).run("old")["state"], "running")
        finally:
            lock.close()
        self.assertEqual(Store(self.root).run("old")["state"], "interrupted")

    def test_web_access(self):
        run = self.load(20, "A")
        client = create_app(self.root).test_client()
        self.assertEqual(client.post("/api/runs?source=SRC-OSM&mode=local").status_code, 403)
        self.assertEqual(client.get("/?run=unknown").status_code, 404)
        self.assertEqual(client.get("/load", headers={"Host": "invalid.example"}).status_code, 400)
        version = self.store.records(run)[0]["version"]
        with client.get(f"/evidence/{version}?run={run}") as response:
            self.assertEqual(json.loads(response.data)["osm_key"], "node/12")
