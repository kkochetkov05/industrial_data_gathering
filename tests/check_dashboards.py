"""Compare the dashboard snapshot with independent counts from six local ZIPs."""
import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import json
import math
from pathlib import Path
from statistics import median, quantiles
from zipfile import ZipFile

from industry_store import Store
from industry_store.dashboards import dashboard_page
from industry_web.app import create_app

SOURCES = ("SRC-OSM", "SRC-005", "SRC-093", "SRC-004", "SRC-002", "SRC-001")


def raw_rows(package):
    with ZipFile(package) as archive:
        return [json.loads(line) for line in archive.read("records.jsonl").splitlines()]


def read_claims(row):
    return {entry["property"]: entry for entry in json.loads(row["claims_json"])}


def check_vacancies(store, rows):
    counts, salaries = Counter(), defaultdict(list)
    for row in rows:
        claims = read_claims(row)
        name = claims["vacancy_category_context"]["value"]["specialisation"]
        offer = claims["vacancy_salary_context"]["value"]
        counts[name] += 1
        if offer["currency"] == "«руб.»" and type(offer["salary_min"]) in (int, float) and offer["salary_min"] > 0:
            salaries[name].append(Decimal(offer["salary_min"]))
    data = dashboard_page(store, None, "vacancies", {})[-1]
    assert data["total"] == len(rows) == 1235 and len(counts) == 9
    for group in data["groups"]:
        name = group["label"]
        values = salaries[name]
        assert group["total"] == counts[name] and group["n"] == len(values)
        assert group["quartiles"] == quantiles(values, n=4, method="inclusive")
    assert [median(salaries[n]) for n in ("Производство", "Металлургия, металлообработка", "Пищевая промышленность")] == [
        Decimal("51434"), Decimal("71319"), Decimal("37293"),
    ]
    assert len(salaries["Добывающая промышленность"]) == 153 and counts["Добывающая промышленность"] == 154
    print("Вакансии:", [(name, counts[name], len(salaries[name]), str(median(salaries[name]))) for name in counts])


def check_msp(store, rows):
    classes = Counter()
    bands = Counter()
    for row in rows:
        claims = read_claims(row)
        code = claims.get("okved_primary_reported") or claims["okved_primary_declared"]
        classes[code["value"][:2]] += 1
        count = claims.get("annual_average_headcount")
        if count is None or count["fact_period"] != "2025":
            bands["missing"] += 1
        else:
            n = int(count["value"])
            bands[("zero", "small", "medium", "large", "largest")[sum(n > b for b in (0, 5, 15, 50))]] += 1
    data = dashboard_page(store, None, "msp", {"period": "2025"})[-1]
    assert {group["code"]: group["total"] for group in data["groups"]} == classes
    assert data["bins"] == {key: bands[key] for key in data["bins"]}
    assert data["periods"] == ["2025"]
    assert (data["total"], data["usable"], bands["zero"], bands["missing"]) == (4003, 1639, 238, 2364)
    assert [classes[key] for key in ("10", "33", "25")] == [685, 453, 443]
    print("МСП:", classes.most_common(3), data["bins"])


def check_osm(store, rows):
    for layer, expected in (("candidates", 262), ("zones", 1793), ("buildings", 3427)):
        counts = Counter()
        for row in rows:
            selected = row["site_candidate"] if layer == "candidates" else (
                row["entity_kind"] == ("industrial_zone" if layer == "zones" else "building"))
            if selected:
                x = 6378137 * math.pi * row["longitude"] / 180
                y = 6378137 * math.log(math.tan(math.pi / 4 + math.radians(row["latitude"]) / 2))
                counts[f"{int(x//20000)},{int(y//20000)}"] += 1
        data = dashboard_page(store, None, "osm", {"layer": layer})[-1]
        assert {cell["id"]: cell["total"] for cell in data["cells"]} == counts
        assert data["total"] == sum(counts.values()) == expected
        print("OSM:", layer, expected, "элементов в", len(counts), "ячейках", counts.most_common(1))


def check_matrix(store, rows):
    quantities = {
        ("SRC-OSM", "Геометрия OSM"): sum(json.loads(r["geometry_json"]) is not None for r in rows["SRC-OSM"]),
        ("SRC-OSM", "Тег product"): sum(bool(json.loads(r["raw_json"])["tags"].get("product")) for r in rows["SRC-OSM"]),
        ("SRC-005", "Среднесписочная численность"): sum("annual_average_headcount" in read_claims(r) for r in rows["SRC-005"]),
        ("SRC-005", "Декларация продукции"): sum("products_declared" in read_claims(r) for r in rows["SRC-005"]),
        ("SRC-093", "Объявления о спросе"): len(rows["SRC-093"]),
        ("SRC-002", "Точка каталога"): sum(json.loads(r["geometry_json"]) is not None for r in rows["SRC-002"]),
        ("SRC-004", "Станция как ориентир"): sum("railway_station_context" in read_claims(r) for r in rows["SRC-004"]),
    }
    result = dashboard_page(store, None, "sources", {})[-1]
    assert len(result["rows"]) == 6 and all(len(row["cells"]) == 5 for row in result["rows"])
    observed = {(row["source"], metric["label"]): metric["count"]
                for row in result["rows"] for cell in row["cells"].values() for metric in cell}
    for key, n in quantities.items():
        assert observed[key] == n, (key, n, observed[key])
    assert list(quantities.values()) == [5765, 12, 1639, 1, 1235, 79, 201]
    print("Матрица:", quantities)


def acceptance(packages, work_dir):
    work_dir.mkdir()
    root = work_dir / "full"
    root.mkdir()
    store = Store(root)
    rows = {source: raw_rows(packages / f"{source}.zip") for source in SOURCES}

    def import_one(target, source, **filters):
        package = packages / f"{source}.zip"
        run = target.import_osm(package, **filters) if source == "SRC-OSM" else target.import_slice(source, package, **filters)
        state = target.run(run)
        assert state["state"] == "completed", state
        return state

    for source in SOURCES:
        assert import_one(store, source)["selected"] == len(rows[source])
    sources, _ = store.analytics(None)
    assert sum(row["total"] for row in sources) == 11350
    assert sum(row["mapped"] for row in sources) == 5844
    check_vacancies(store, rows["SRC-093"])
    check_msp(store, rows["SRC-005"])
    check_osm(store, rows["SRC-OSM"])
    check_matrix(store, rows)
    snapshot = [dashboard_page(store, None, view, {}) for view in ("vacancies", "msp", "osm", "sources")]
    assert import_one(store, "SRC-093")["added"] == 0
    partial = import_one(store, "SRC-OSM", site_candidate=True)
    assert (partial["selected"], partial["added"]) == (262, 0)
    assert snapshot == [dashboard_page(store, None, view, {}) for view in ("vacancies", "msp", "osm", "sources")]
    partial_root = work_dir / "partial"
    partial_root.mkdir()
    partial_store = Store(partial_root)
    client = create_app(partial_root).test_client()
    assert "Пока нет загруженных записей" in client.get("/analytics").text
    assert import_one(partial_store, "SRC-OSM", site_candidate=True)["selected"] == 262
    view, sources, _, data = dashboard_page(partial_store, None, None, {})
    assert view == "osm" and [(row["total"], row["mapped"]) for row in sources] == [(262, 262)]
    assert data["total"] == 262
    assert dashboard_page(partial_store, None, "osm", {"layer": "zones"})[-1]["total"] == 0
    print("Сводка 11350 / 5844. Полный и частичный повтор совпали. Пустая база и первый частичный импорт прошли.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", required=True, type=Path)
    parser.add_argument("--work-dir", required=True, type=Path)
    args = parser.parse_args()
    acceptance(args.packages, args.work_dir)
