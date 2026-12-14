import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from industry_store import Store
from industry_web.app import create_app, percentage

class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store(self.root)
        app = create_app(self.root)
        app.testing = True
        self.client = app.test_client()

    def insert_records(self, source, claims_by_key, *, mapped=()):
        # Seed normalized edge cases independently of historical package validation.
        with self.store.db() as db:
            run = f"test-{source}"
            db.execute("INSERT INTO runs(id,source,started,state,phase,selection) VALUES (?,?,'','completed','','')",
                       (run, source))
            for key, claims in claims_by_key:
                version = db.execute("INSERT INTO versions(source,key,digest,payload) VALUES (?,?,'',?)",
                                     (source, key, json.dumps({"kind": "catalog_entry",
                                                               "claims_json": json.dumps(claims),
                                                               "geometry": {"type": "Point"} if key in mapped else None}))).lastrowid
                db.execute("INSERT INTO current_records VALUES (?,?,?,?,'')", (source, key, version, run))

    def test_empty_and_combined_totals(self):
        self.assertIn("Пока нет загруженных записей", self.client.get("/analytics").text)
        self.assertIn("Для этого источника пока нет загруженных записей",
                      self.client.get("/analytics?source=SRC-005").text)
        self.assertEqual(self.client.get("/analytics?source=unknown").status_code, 404)
        self.insert_records("SRC-005", [("org", [{"property": "annual_average_headcount", "value": 0}])])
        sources, detail = self.store.analytics(None)
        self.assertEqual([(row["source"], row["total"], row["mapped"]) for row in sources], [("SRC-005", 1, 0)])
        self.assertEqual(detail["indicators"]["headcount"], 1)
        self.assertIn("Указана среднесписочная численность — 1 / 1", self.client.get("/analytics?source=SRC-005").text)

    def test_geometry_statuses_are_plain_text(self):
        self.insert_records("SRC-005", [("zero", [])])
        self.insert_records("SRC-002", [("one", [])], mapped=("one",))
        self.insert_records("SRC-001", [("mapped", []), ("unmapped", [])], mapped=("mapped",))
        html = self.client.get("/analytics?view=sources").text
        for label in ("Нет", "Да", "Частично"):
            with self.subTest(label=label):
                self.assertRegex(html, rf'>С геометрией</span>\s+{label}\s+</td>')

    def test_cities_group_arrays_gaps_and_other_with_examples(self):
        def city(value):
            return {"property": "catalog_city_label", "value": value}
        records = [(f"city-{i}", [city(f"Город {i:02d}")]) for i in range(10)]
        records.extend([
            ("z-duplicate", [city(["Город 00", " Город 00  ", " ", None]), city("Город 00")]),
            ("a-duplicate", [city("Город 00")]),
            ("multi", [city([" Новотроицк, Оренбургская область ", "Орск"])]),
            ("empty", [city([" ", None])]),
            ("missing", []),
        ])
        self.insert_records("SRC-001", reversed(records))
        _, detail = self.store.analytics("SRC-001")
        groups = {group["label"]: group for group in detail["groups"]}
        self.assertEqual(sum(group["total"] for group in groups.values()), len(records))
        self.assertEqual((groups["Город 00"]["total"], groups["Город 00"]["example"]["key"]), (3, "a-duplicate"))
        self.assertEqual((groups["Несколько меток"]["total"], groups["Не указано"]["total"]), (1, 2))
        html = self.client.get("/analytics?source=SRC-001").text
        self.assertIn("Другие города", html)
        self.assertIn("<details", html)
        self.assertLess(html.index("Показать другие города"), html.index("Город 08"))
        self.assertLess(html.index("Город 08"), html.index("Город 09"))
        example = groups["Город 00"]["example"]
        self.assertIn(f'/record/{example["version"]}?run={example["run"]}', html)

    def test_vacancy_categories_count_each_current_key_once(self):
        def category(value):
            return {"property": "vacancy_category_context", "value": {"specialisation": value}}
        self.insert_records("SRC-093", [
            ("repeat", [category("Производство"), category(" Производство ")]),
            ("multi", [category("Производство"), category("Добыча")]),
            ("empty", [category(None)]),
        ])
        with self.store.db() as db:
            db.execute("INSERT INTO versions(source,key,digest,payload) VALUES ('SRC-093','repeat','old','{}')")
        _, detail = self.store.analytics("SRC-093")
        self.assertEqual({group["label"]: group["total"] for group in detail["groups"]},
                         {"Производство": 1, "Несколько меток": 1, "Не указано": 1})

    def test_read_failure_surfaces(self):
        with self.store.db() as db:
            db.execute("ALTER TABLE current_records RENAME TO unavailable")
        with self.assertRaises(sqlite3.OperationalError):
            self.client.get("/analytics")

    def test_percentage(self):
        self.assertEqual([percentage(count, total) for count, total in [(0, 0), (0, 4), (1, 4003), (2, 3)]],
                         ["—", "0,0%", "<0,1%", "66,7%"])
