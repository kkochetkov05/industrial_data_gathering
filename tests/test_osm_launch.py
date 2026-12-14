import json
import re
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from industry_store import Store
from industry_store.package_osm import build_package
from industry_store.source_slices import MAX_ZIP
from industry_store.read_osm import MAX_OSM_BYTES, osm_rows
from industry_web.app import create_app
from test_package_osm import qualified_row


class OsmLaunchTest(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)
        self.app = create_app(self.root)
        self.client = self.app.test_client()
        self.store = Store(self.root)
        rows = [qualified_row(i) for i in range(1, 4)]
        rows[-1]["qualification"]["role"] = "industrial_building_context"
        source = self.root / "input.jsonl"
        source.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        self.package = build_package(source, self.root)
        token = re.search(rb'data-token="([^"]+)', self.client.get("/load").data)[1]
        self.headers = {"X-Import-Token": token.decode()}

    def start(self, query, data=None, expected=202):
        response = self.client.post("/api/runs?" + query, data=data, headers=self.headers)
        self.assertEqual(response.status_code, expected, response.get_data(as_text=True))
        return response.json

    def wait_result(self, run):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = self.client.get(f"/api/runs/{run}").json
            if row["state"] != "running":
                return row
            time.sleep(0.01)
        self.fail(f"Run {run} did not complete")

    def test_running_upload_is_visible_to_new_client_and_publishes_atomically(self):
        paused, proceed = threading.Event(), threading.Event()

        def pause_after_two(*args):
            for line, row in enumerate(osm_rows(*args), 1):
                if line == 3:
                    paused.set()
                    if not proceed.wait(5):
                        raise RuntimeError("Test did not release import")
                yield row

        self.addCleanup(proceed.set)
        with patch("industry_store.read_osm.osm_rows", pause_after_two):
            run = self.start("source=SRC-OSM&mode=file", self.package.read_bytes())["id"]
            try:
                self.assertTrue(paused.wait(2))
                reopened = self.app.test_client()
                self.assertIn(f'id="latest" type="application/json">"{run}"'.encode(),
                              reopened.get("/load").data)
                state = reopened.get(f"/api/runs/{run}").json
                self.assertEqual(state["state"], "running")
                self.assertEqual(state["progress"]["processed"], 2)
                self.assertEqual(state["progress"]["total"], 3)
                self.assertGreater(state["progress"]["eta_seconds"], 0)
                self.assertFalse(self.store.records())
                busy = self.start("source=SRC-OSM&mode=local", expected=409)
                self.assertEqual(busy["id"], run)
            finally:
                proceed.set()
            state = self.wait_result(run)
        self.assertEqual((state["received"], state["selected"], state["added"]), (3, 3, 3))
        self.assertEqual(len(self.store.records(run)), 3)
        saved = self.root / "var/runs" / run / "raw/package.zip"
        self.assertEqual(saved.read_bytes(), self.package.read_bytes())

    def test_local_filters_repeat_bad_archive(self):
        page = self.client.get("/load").get_data(as_text=True)
        self.assertIn("3 записей", page)
        run = self.start("source=SRC-OSM&mode=local&site_candidate=true&role=production_site_candidate")["id"]
        row = self.wait_result(run)
        self.assertEqual((row["received"], row["selected"], row["added"]), (3, 2, 2))
        repeat = self.start("source=SRC-OSM&mode=local&site_candidate=true")["id"]
        self.assertEqual(self.wait_result(repeat)["added"], 0)
        empty = self.start("source=SRC-OSM&mode=local&kind=site_candidate&site_candidate=false")["id"]
        self.assertEqual(self.wait_result(empty)["state"], "completed")
        self.assertEqual(self.store.records(empty), [])
        failed = self.start("source=SRC-OSM&mode=file", b"bad zip")["id"]
        error = self.wait_result(failed)
        self.assertEqual(error["state"], "failed")
        self.assertIn("SRC-OSM/1", error["error"])
        self.assertIn("Проверка состава", error["phase"])
        with self.client.get(f"/api/runs/{failed}/log") as response:
            self.assertIn("Ошибка", response.get_data(as_text=True))
        self.assertEqual(len(self.store.records()), 2)

    def test_limits_and_no_client_paths(self):
        for source, limit in (("SRC-005", MAX_ZIP), ("SRC-OSM", MAX_OSM_BYTES)):
            with self.subTest(source=source):
                response = self.client.post(
                    "/api/runs?source=" + source + "&mode=file", headers=self.headers,
                    environ_overrides={"CONTENT_LENGTH": str(limit + 1)},
                )
                self.assertEqual(response.status_code, 413)
        self.start("source=SRC-OSM&mode=local&path=/tmp/other.zip", expected=400)
        self.assertEqual(self.store.runs(), [])
