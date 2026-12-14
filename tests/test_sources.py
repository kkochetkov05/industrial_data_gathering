import json
import re
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from industry_store import Store
from industry_store.package_sources import write_slice
from industry_store.spatial import intersects
from industry_store.trudvsem import LAST_PAGE, page_name
from industry_web.app import create_app

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = "Производство"
ENERGY = "Электроэнергетика"


def vacancy(key, category=PRODUCTION, region="5600000000000"):
    return {"vacancy": {"id": key, "region": {"region_code": region}, "category": {"specialisation": category},
                        "job-name": f"Вакансия {key}"}}


def page(*items, total=2):
    return json.dumps({"status": "200", "meta": {"total": total},
                       "results": {"vacancies": items} if items else {}}).encode()


class TrudTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root)

    def test_collection_selects_after_retention_and_timeout_is_recoverable(self):
        pages = [page(vacancy("prod"), vacancy("energy", ENERGY)), page()]
        pauses, progress = [], []
        run = self.store.collect_trudvsem(categories=[ENERGY], fetch=lambda i: (200, pages[i]),
                                          pause=pauses.append, on_progress=progress.append)
        state = self.store.run(run)
        self.assertEqual((state["state"], state["received"], state["selected"], state["regional_unique"]),
                         ("completed", 2, 1, 2))
        self.assertEqual(pauses, [2])
        self.assertEqual({stamp["unit"] for stamp in progress}, {"pages", "rows"})
        raw = self.store.var / "runs" / run / "raw"
        self.assertEqual((raw / page_name(0)).read_bytes(), pages[0])
        self.assertEqual((raw / page_name(1)).read_bytes(), pages[1])
        [record] = self.store.records(run)
        self.assertEqual(record["key"], "energy")
        with create_app(self.root).test_client() as client:
            response = client.get(f"/evidence/{record['version']}?run={run}")
            self.assertEqual(json.loads(response.data)["id"], "energy")
            with client.get(f"/api/artifacts/{record['version']}/0?run={run}") as original:
                self.assertEqual(original.data, pages[0])

        def fail_second(i):
            if i:
                raise socket.gaierror()
            return 200, pages[0]

        failed = self.store.collect_trudvsem(fetch=fail_second, pause=lambda _: None)
        state = self.store.run(failed)
        self.assertEqual(state["state"], "failed")
        self.assertIn("DNS", state["error"])
        self.assertTrue((self.store.var / "runs" / failed / "raw" / page_name(0)).exists())
        self.assertEqual(self.store.records(failed), [])
        self.assertEqual(len(self.store.records()), 1)

    def test_empty_http_and_validation_errors(self):
        empty = self.store.collect_trudvsem(fetch=lambda _: (200, page(total=0)))
        self.assertEqual((self.store.run(empty)["state"], self.store.run(empty)["selected"]), ("completed", 0))
        for status, body, message in [
            (503, b"Unavailable", "HTTP 503"),
            (200, page(vacancy("wrong", region="77")), "региону"),
            (200, b'{"status":200}', "Некорректная страница"),
            (200, page(total=10001), "10 000"),
        ]:
            with self.subTest(message=message):
                run = self.store.collect_trudvsem(fetch=lambda _: (status, body))
                self.assertIn(message, self.store.run(run)["error"])
                self.assertEqual((self.store.var / "runs" / run / "raw" / page_name(0)).read_bytes(), body)

    def test_page_bound(self):
        calls = []

        def fetch(i):
            calls.append(i)
            return 200, page(vacancy(str(i)))

        run = self.store.collect_trudvsem(fetch=fetch, pause=lambda _: None)
        self.assertEqual(calls, list(range(LAST_PAGE + 1)))
        self.assertIn("без завершающей пустой страницы", self.store.run(run)["error"])
        self.assertEqual(self.store.records(), [])

    def test_web_collect_retains_running_job_and_conflict_then_publishes(self):
        entered, release = threading.Event(), threading.Event()

        def fetch(i):
            if i:
                return 200, page()
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            return 200, page(vacancy("prod"), vacancy("energy", ENERGY))

        collect = Store.collect_trudvsem

        def replay(store, **options):
            return collect(store, fetch=fetch, pause=lambda _: None, **options)

        with patch.object(Store, "collect_trudvsem", replay), create_app(self.root).test_client() as client:
            token = re.search(rb'data-token="([^"]+)', client.get("/load").data)[1].decode()
            headers = {"X-Import-Token": token}
            query = {"source": "SRC-093", "mode": "api", "category": ENERGY}
            response = client.post("/api/runs", query_string=query, headers=headers)
            self.assertEqual(response.status_code, 202)
            run = response.json["id"]
            self.assertTrue(entered.wait(2))
            try:
                self.assertIn(f'id="latest" type="application/json">"{run}"'.encode(), client.get("/load").data)
                self.assertEqual(client.get("/api/runs/" + run).json["progress"]["total"], None)
                conflict = client.post("/api/runs", query_string=query, headers=headers)
                self.assertEqual((conflict.status_code, conflict.json["id"]), (409, run))
                self.assertIn(b'id="total">0</b>', client.get("/").data)
            finally:
                release.set()
            deadline = time.monotonic() + 5
            while self.store.run(run)["state"] == "running" and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertIn(b'id="total">1</b>', client.get("/", query_string={"run": run}).data)


class SliceTests(unittest.TestCase):
    def test_polygon_intersection_including_hole_and_geometry_absence(self):
        data = json.dumps({"type": "MultiPolygon", "coordinates": [[
            [[0, 0], [8, 0], [8, 8], [0, 8], [0, 0]],
            [[2, 2], [4, 2], [4, 4], [2, 4], [2, 2]],
        ]]})
        self.assertTrue(intersects(data, 7, 7, 9, 9))
        self.assertTrue(intersects(data, 5, 5, 6, 6))
        self.assertFalse(intersects(data, 2.5, 2.5, 3, 3))
        self.assertFalse(intersects(None, 0, 0, 8, 8))

    def test_archive_path_and_wrong_hash_leave_empty_result(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            zip_path = root / "bad.zip"
            store = Store(root)
            write_slice(zip_path, "SRC-005", [], {}, "2026-11-10")
            with ZipFile(zip_path) as archive:
                manifest = json.loads(archive.read("manifest.json"))
            manifest["files"]["records.jsonl"]["sha256"] = "0" * 64
            for extra in [None, "../outside.json"]:
                with ZipFile(zip_path, "w") as archive:
                    archive.writestr("records.jsonl", b"")
                    archive.writestr("manifest.json", json.dumps(manifest))
                    if extra:
                        archive.writestr(extra, b"{}")
                failed = store.import_slice("SRC-005", zip_path)
                self.assertIn("путь" if extra else "SHA-256", store.run(failed)["error"])
                self.assertEqual(store.records(), [])
                self.assertFalse((root / "outside.json").exists())
