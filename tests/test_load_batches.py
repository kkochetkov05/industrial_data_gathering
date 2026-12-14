import json
import re
import socket
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from zipfile import ZipFile

from industry_store import Store
from industry_store.package_osm import build_package
from industry_store.package_sources import write_slice
from industry_store.source_slices import metadata
from industry_store.store import now
from industry_store.trudvsem import append_page, collect_pass, page_name, page_url
from industry_web.app import create_app
from test_package_osm import qualified_row


class LoadBatches(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.client = create_app(self.root).test_client()
        self.store = Store(self.root)
        token = re.search(rb'data-token="([^"]+)', self.client.get("/load").data)[1].decode()
        self.headers = {"X-Import-Token": token}

    def start(self, action, sources, status=202):
        response = self.client.post("/api/load-batches", headers=self.headers,
                                    json={"action": action, "sources": sources})
        self.assertEqual(response.status_code, status, response.text)

    def wait(self):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            batch = self.client.get("/api/load-batches").json["batch"]
            if batch["state"] != "running":
                return batch["items"]
            time.sleep(.02)
        self.fail("Операция не завершилась")

    def cards(self):
        return {card["id"]: card for card in self.client.get("/api/sources").json}

    def test_batch_import_takes_every_record_and_continues_after_missing_source(self):
        source = self.root / "qualified.jsonl"
        rows = [qualified_row(12), qualified_row(13)]
        rows[1]["qualification"]["role"] = "industrial_building_context"
        source.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        build_package(source, self.root)
        self.assertTrue(self.cards()["SRC-OSM"]["local"])
        self.assertIsNone(self.cards()["SRC-OSM"]["imported_run"])
        self.start("import", ["SRC-005", "SRC-OSM"])
        failed, imported = self.wait()
        self.assertEqual(failed["state"], "failed")
        self.assertEqual((imported["state"], imported["count"]), ("completed", 2))
        self.assertEqual(self.cards()["SRC-OSM"]["imported_run"], imported["run"])
        self.assertEqual(len(self.store.records()), 2)
        proof = self.store.records(imported["run"])[0]
        self.assertEqual(self.client.get(f'/evidence/{proof["version"]}?run={imported["run"]}').status_code, 200)

    def test_install_then_import_replays_pages_and_preserves_package_on_failure(self):
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        vacancy = {"id": "test-key", "job-name": "Рабочий", "region": {"region_code": "5600000000000"},
                   "category": {"specialisation": "Производство"}}
        calls = []

        def fetch(page):
            calls.append(page)
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            if len(calls) == 1:
                raise TimeoutError()
            items = [{"vacancy": vacancy}] if page == 0 else []
            return 200, json.dumps({"status": "200", "meta": {"total": 1},
                                    "results": {"vacancies": items}}).encode()

        with patch("industry_store.acquisition.collect_pass",
                   side_effect=lambda *args, **kwargs: collect_pass(*args, fetch=fetch, pause=lambda _: None, **kwargs)):
            self.start("install", ["SRC-093"])
            self.assertTrue(entered.wait(2))
            self.start("import", ["SRC-093"], 409)
            self.assertEqual(self.client.get("/api/load-batches").json["batch"]["state"], "running")
            release.set()
            [item] = self.wait()
        self.assertEqual((item["state"], item["count"]), ("completed", 1))
        self.assertEqual(calls, [0, 0, 1])
        self.assertFalse(self.store.records())
        package = self.root / "var/packages/SRC-093.zip"
        original = package.read_bytes()

        def fail(_):
            raise socket.gaierror()

        with patch("industry_store.acquisition.collect_pass",
                   side_effect=lambda *args, **kwargs: collect_pass(*args, fetch=fail, pause=lambda _: None, **kwargs)):
            self.start("install", ["SRC-093"])
            [item] = self.wait()
        self.assertIn("DNS", item["error"])
        self.assertEqual(package.read_bytes(), original)
        self.start("import", ["SRC-093"])
        [item] = self.wait()
        self.assertEqual((item["state"], item["count"]), ("completed", 1))
        self.assertEqual(self.cards()["SRC-093"]["imported_run"], item["run"])
        [record] = self.store.records()
        with self.client.get(f'/evidence/{record["version"]}?run={item["run"]}') as proof:
            self.assertEqual(proof.json if proof.is_json else json.loads(proof.data), vacancy)

    def test_rejects_bad_selection_and_recovers_interrupted_batch(self):
        self.assertEqual(self.client.post("/api/load-batches", json={}).status_code, 403)
        self.start("import", [], 400)
        self.start("install", ["SRC-093", "SRC-093"], 400)
        self.start("install", ["../outside"], 400)
        with self.store.db() as db:
            db.execute("INSERT INTO load_batches VALUES ('old','install','','running','[]')")
        create_app(self.root)
        self.assertEqual(self.client.get("/api/load-batches").json["batch"]["state"], "interrupted")

    def test_premature_empty_page_keeps_previous_package_and_rejects_short_zip(self):
        vacancy = {"id": "test-key", "region": {"region_code": "5600000000000"},
                   "category": {"specialisation": "Производство"}}

        def make_pass(total):
            pages, evidence, selected, seen = [], {}, {}, set()
            stamp = now()
            for index, items in enumerate(([{"vacancy": vacancy}], [])):
                body = json.dumps({"status": 200, "meta": {"total": total},
                                   "results": {"vacancies": items}}).encode()
                name = page_name(index)
                evidence[name] = body
                receipt = dict(page=index, url=page_url(index), completed_at=stamp, sha256=metadata(body)["sha256"])
                append_page(body, receipt, selected, seen)
                pages.append(receipt)
            return list(selected.values()), evidence, stamp, dict(pages=pages, regional_received=1, regional_unique=1)

        package = self.root / "var/packages/SRC-093.zip"
        rows, evidence, acquired, fields = make_pass(1)
        write_slice(package, "SRC-093", rows, evidence, acquired, **fields)
        previous = package.read_bytes()
        rows, evidence, acquired, fields = make_pass(3)

        with patch("industry_store.acquisition.collect_pass", side_effect=lambda *args, **kwargs: collect_pass(
            *args, fetch=lambda index: (200, evidence[page_name(index)]), pause=lambda _: None, **kwargs
        )):
            self.start("install", ["SRC-093"])
            [failed] = self.wait()
        self.assertIn("ожидалось 3, получено 1", failed["error"])
        self.assertEqual(package.read_bytes(), previous)
        self.assertEqual(self.store.records(), [])

        short = self.root / "short.zip"
        write_slice(short, "SRC-093", rows, evidence, acquired, **fields)
        run = self.store.import_slice("SRC-093", short)
        self.assertEqual(self.store.run(run)["state"], "failed")
        self.assertIn("ожидалось 3, получено 1", self.store.run(run)["error"])

    def test_status_rejects_missing_or_changed_zip_members_after_import(self):
        source = self.root / "qualified.jsonl"
        source.write_text(json.dumps(qualified_row(12)) + "\n", encoding="utf-8")
        package = build_package(source, self.root)
        self.start("import", ["SRC-OSM"])
        [imported] = self.wait()
        self.assertEqual(self.cards()["SRC-OSM"]["imported_run"], imported["run"])
        with ZipFile(package) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
        changed = dict(members)
        rows = members["records.jsonl"]
        changed["records.jsonl"] = b" " + rows[1:]
        for contents in ({"manifest.json": members["manifest.json"]}, changed, members):
            with ZipFile(package, "w") as archive:
                for name, body in contents.items():
                    archive.writestr(name, body)
            card = self.cards()["SRC-OSM"]
            if contents is members:
                self.assertEqual(card["imported_run"], imported["run"])
            else:
                self.assertIsNone(card["local"]["manifest"])
                self.assertIsNone(card["imported_run"])
                self.assertIn("Пакет не распознан", self.client.get("/load").text)
            self.assertEqual(len(self.store.records()), 1)

    def test_manual_sources_have_import_only_and_explain_why(self):
        for source, reason in (("SRC-001", "HTTP 403"), ("SRC-004", "Сертификат")):
            card = self.cards()[source]
            self.assertFalse(card["can_install"])
            self.assertIn("local", card["modes"])
            self.assertIn(reason, card["install_reason"])
            self.start("install", [source])
            [failed] = self.wait()
            self.assertIn(reason, failed["error"])
