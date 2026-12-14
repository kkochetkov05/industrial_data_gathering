import json
import math
from decimal import Decimal
from tempfile import TemporaryDirectory
import unittest

from industry_store import Store
from industry_store.dashboards import (
    GRID_STEP, cell_bounds, concentrations, dashboard_page, headcount, headcount_band, msp,
    okved_choice, osm_cell, projected_cell, quartiles, salary_lower, vacancies,
)
from industry_web.app import create_app


def claim(prop, value, period=None):
    return {"property": prop, "value": value, "fact_period": period}


class DashboardTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        self.client = create_app(folder.name).test_client()

    def insert(self, source, rows):
        with self.store.db() as db:
            run = source + "-run"
            db.execute("INSERT INTO runs(id,source,started,state,phase,finished,selection) "
                       "VALUES (?,?,?,'completed','Готово',?,'{}')",
                       (run, source, "2026-12-09T00:00:00+00:00", "2026-12-09T00:00:00+00:00"))
            for key, fields in rows:
                payload = dict(fields)
                payload["claims_json"] = json.dumps(payload.pop("claims", []))
                version = db.execute("INSERT INTO versions(source,key,digest,payload) VALUES (?,?,'',?)",
                                     (source, key, json.dumps(payload))).lastrowid
                db.execute("INSERT INTO observations VALUES (?,?,'','','','')", (run, version))
                db.execute("INSERT INTO current_records VALUES (?,?,?,?,'')", (source, key, version, run))

    def test_quartiles_and_salary_scope(self):
        self.assertEqual(quartiles([100, 200, 300, 400]), [175, 250, 325])
        self.assertEqual(quartiles([Decimal("0.5")]), [Decimal("0.5")] * 3)
        def salary(amount, currency="«руб.»"):
            return claim("vacancy_salary_context", dict(salary_min=amount, currency=currency))
        valid = salary(51434)
        for unusable in [salary(0), salary(None), salary(-2), salary("50"), salary(True), salary(float("inf")),
                         salary(500, "USD"), salary(500, None), claim("vacancy_salary_context", {})]:
            self.assertIsNone(salary_lower([unusable]))
        self.assertEqual(salary_lower([valid, valid]), 51434)
        self.assertIsNone(salary_lower([valid, salary(45)]))
        production = claim("vacancy_category_context", {"specialisation": "Производство"})
        self.insert("SRC-093", [
            ("a", {"claims": [production, production, valid, valid]}),
            ("b", {"claims": [production, salary(0)]}),
            ("c", {"claims": [salary(15)]}),
            ("d", {"claims": [production, claim("vacancy_category_context", {"specialisation": "Добыча"})]}),
        ])
        with self.store.db() as db:
            result = vacancies(db, {"category": "Производство"})
        self.assertEqual([x["total"] for x in result["groups"]], [2, 1, 1])
        self.assertEqual(result["selected"]["quartiles"], [51434] * 3)
        self.assertEqual(result["selected"]["n"], 1)
        self.assertEqual([row["key"] for row in result["listing"]["rows"]], ["a", "b"])
        self.assertIn("Вакансии и предлагаемые зарплаты", self.client.get("/analytics").text)

    def test_vacancy_page_link_keeps_category(self):
        category = claim("vacancy_category_context", {"specialisation": "Производство"})
        self.insert("SRC-093", [(f"{n:02d}", {"claims": [category]}) for n in range(26)])
        query = {"view": "vacancies", "category": "Производство"}
        first = self.client.get("/analytics", query_string=query)
        self.assertIn('rel="next"', first.text)
        self.assertIn('Страница 1 из 2', first.text)
        second = self.client.get("/analytics", query_string=query | {"page": 2})
        self.assertIn('Страница 2 из 2', second.text)
        self.assertEqual(second.text.count('href="/record/'), 1)

    def test_msp_selects_one_basis_and_one_period(self):
        def sc(value, year):
            return claim("annual_average_headcount", value, year)
        def code(basis, value):
            return claim("okved_primary_" + basis, value, "2026-11-10")
        self.assertEqual(okved_choice({"okved_primary_reported": [code("reported", "25.11")]})[3], {"2026-11-10"})
        self.insert("SRC-005", [
            ("a", {"claims": [code("declared", "33.1"), code("reported", "10.5"), sc("0", "2025"),
                              sc(0, "2025"), sc(42, "2024")]}),
            ("b", {"claims": [code("declared", "10.51"), sc(6, "2025"), sc(7, "2025")]}),
            ("c", {"claims": [code("declared", "10.51"), sc(5, "2024")]}),
            ("d", {"claims": [code("reported", "incorrect"), sc(-5, "2025")]}),
        ])
        with self.store.db() as db:
            result = msp(db, {"industry": "10", "period": "2025", "band": "zero"})
            previous = msp(db, {"industry": "10", "period": "2024"})
        self.assertEqual(result["basis"], {"reported": 1, "declared": 2, "missing": 1})
        self.assertEqual(result["scoped"], 3)
        self.assertEqual(result["periods"], ["2025", "2024"])
        self.assertEqual(result["usable"], 1)
        self.assertEqual((result["bins"]["zero"], result["bins"]["conflict"], result["bins"]["missing"]), (1, 1, 1))
        self.assertEqual([row["key"] for row in result["listing"]["rows"]], ["a"])
        self.assertEqual((previous["bins"]["large"], previous["bins"]["small"], previous["bins"]["missing"]), (1, 1, 1))
        self.assertEqual(sum(group["total"] for group in result["groups"]), 4)
        self.assertEqual(result["groups"][0]["codes"]["10.51"]["total"], 2)

    def test_headcount_interval_edges(self):
        edges = {0: "zero", 1: "small", 5: "small", 6: "medium", 15: "medium", 16: "large",
                 50: "large", 51: "largest"}
        for n, label in edges.items():
            self.assertEqual(headcount_band({headcount(str(n))}), (label, n))
        for value in (None, True, 1.5, -1, "-1", "", "1.5"):
            self.assertIsNone(headcount(value))

    def test_osm_grid_boundary_and_multigeometry(self):
        [_, [latitude, longitude]] = cell_bounds(0, 0)
        self.assertEqual(projected_cell(GRID_STEP, GRID_STEP), (1, 1))
        self.assertEqual(projected_cell(-0.1, math.nextafter(GRID_STEP, 0)), (-1, 0))
        self.assertEqual(osm_cell(0, 0), (0, 0))
        shape = {"type": "MultiPolygon", "coordinates": [[[[0, 0], [1, 0], [1, 1], [0, 0]]]]}
        self.insert("SRC-OSM", [
            ("west", {"site_candidate": True, "kind": "building", "role": "site",
                      "latitude": 0, "longitude": -0.001, "geometry": shape}),
            ("east", {"site_candidate": True, "kind": "industrial_zone", "role": "zone",
                      "latitude": latitude * 1.01, "longitude": longitude * 1.01, "geometry": shape}),
        ])
        with self.store.db() as db:
            result = concentrations(db, {"cell": "-1,0"})
            zones = concentrations(db, {"layer": "zones"})
        self.assertEqual([(cell["id"], cell["total"]) for cell in result["cells"]], [("-1,0", 1), ("1,1", 1)])
        self.assertEqual([row["key"] for row in result["listing"]["rows"]], ["west"])
        self.assertEqual(sum(cell["total"] for cell in zones["cells"]), 1)
        html = self.client.get("/analytics?view=osm").text
        self.assertNotIn("MultiPolygon", html)
        self.assertNotIn('data-geometry=', html)

    def test_matrix_empty_zero_not_extracted_positive_and_period(self):
        self.assertIn("Источник не загружен", self.client.get("/analytics").text)
        self.insert("SRC-093", [
            ("a", {"claims": [claim("vacancy_address_context", {"address": [{"location": " "}]}),
                              claim("vacancy_salary_context", {"salary_min": 0, "salary": ""})]}),
        ])
        self.insert("SRC-005", [
            ("a", {"claims": [claim("annual_average_headcount", 0, "2025"),
                              claim("annual_average_headcount", "0", "2025"),
                              claim("products_declared", [{"КодПрод": "25.1"}], "2026-11-10")]}),
        ])
        _, _, _, matrix = dashboard_page(self.store, None, "sources", {})
        rows = {row["source"]: row for row in matrix["rows"]}
        self.assertEqual(sum(len(row["cells"]) for row in rows.values()), 30)
        self.assertEqual(rows["SRC-004"]["total"], 0)
        jobs = rows["SRC-093"]["cells"]
        self.assertEqual(jobs["location"][0]["count"], 0)
        self.assertIsNone(jobs["location"][0]["example"])
        self.assertEqual(jobs["staff"][1]["count"], 0)
        self.assertEqual(jobs["capacity"], [])
        counts = rows["SRC-005"]["cells"]["staff"][0]
        self.assertEqual((counts["count"], counts["periods"], counts["example"]["key"]), (1, {"2025"}, "a"))
        self.assertEqual(rows["SRC-005"]["cells"]["products"][0]["count"], 1)
        html = self.client.get("/analytics?view=sources&question=products").text
        self.assertIn("Показатель не выделен", html)
        self.assertIn("Декларация продукции", html)
        self.assertIn("2026-11-10", html)

    def test_other_real_source_defaults_to_matrix_and_loading_links(self):
        self.insert("SRC-002", [("only", {})])
        self.assertIn("Пригодность и наполненность источников", self.client.get("/analytics").text)
        available = self.client.get("/analytics?view=data").text
        self.assertIn("Источник Работа России не загружен", available)
        self.assertIn("/load?source=SRC-093", available)
        self.assertIn('name="install" value="SRC-093"', self.client.get("/load?source=SRC-093").text)
