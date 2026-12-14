"""Read-only aggregations over the current source keys."""
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP
import json
import math
from pathlib import Path
import re

from .store import analytics_totals, claim_group, record_scope

DASHBOARDS = {
    "vacancies": ("SRC-093", "Вакансии и зарплаты"),
    "msp": ("SRC-005", "Отраслевая структура МСП"),
    "osm": ("SRC-OSM", "Промышленная география"),
}
OSM_LAYERS = {
    "candidates": ({"candidate": True}, "Кандидаты площадок"),
    "zones": ({"kind": ["industrial_zone"]}, "Промзоны"),
    "buildings": ({"kind": ["building"]}, "Промышленные здания"),
}
CLASSES = json.loads(Path(__file__).with_name("okved_classes.json").read_text(encoding="utf-8"))
BASIS = {"reported": "Отчётный", "declared": "Заявленный"}
BANDS = {"zero": "0", "small": "1–5", "medium": "6–15", "large": "16–50", "largest": "51+",
         "missing": "Нет сведений", "conflict": "Требует проверки"}
QUESTIONS = {"identity": "Идентификация", "location": "Расположение", "staff": "Кадры",
             "products": "Продукция", "capacity": "Мощности"}
PAGE_SIZE = 25
GRID_STEP = 20_000
EARTH_RADIUS = 6_378_137


def dashboard_page(store, source, requested, options):
    with store.db() as db:
        db.execute("BEGIN")
        totals = analytics_totals(db)
        available = {row["source"]: row["total"] for row in totals}
        view = "sources" if source is not None else requested
        if view in (None, "data"):
            fallback = "vacancies" if view == "data" else "sources"
            view = next((name for name, (identifier, _) in DASHBOARDS.items() if identifier in available), fallback)
        if view == "sources":
            sources, selected = store.analytics_detail(db, totals, source)
            return view, sources, selected, matrix(db, available, options.get("question"))
        identifier = DASHBOARDS[view][0]
        if identifier not in available:
            return view, totals, None, None
        read = {"vacancies": vacancies, "msp": msp, "osm": concentrations}[view]
        return view, totals, None, read(db, options)


def records(db, source, *, osm_filter=None, matrix_fields=False):
    scope, params = record_scope(None, {"source": [source], **(osm_filter or {})})
    if osm_filter is not None:
        fields = """, json_extract(v.payload, '$.longitude') AS longitude,
                     json_extract(v.payload, '$.latitude') AS latitude,
                     json_extract(v.payload, '$.role') AS role"""
    else:
        fields = ", json_extract(v.payload, '$.claims_json') AS claims"
        if matrix_fields:
            fields += ", json_extract(v.payload, '$.geometry.type') AS geometry"
            if source == "SRC-OSM":
                fields += """, json_extract(json_extract(v.payload, '$.raw_json'), '$.tags.product') AS product"""
    return db.execute(f"""
        SELECT v.key, r.version, r.run, json_extract(v.payload, '$.name') AS name {fields}
        {scope} ORDER BY v.key
    """, params)


def claims_by_property(row):
    claims = defaultdict(list)
    for claim in json.loads(row["claims"] or "[]"):
        claims[claim["property"]].append(claim)
    return claims


def page_of(rows, options):
    total = len(rows)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, options.get("page", 1)), pages)
    offset = (page - 1) * PAGE_SIZE
    return dict(rows=rows[offset:offset + PAGE_SIZE], total=total, page=page, pages=pages)


def salary_lower(claims):
    values = set()
    for claim in claims:
        value = claim.get("value")
        if not isinstance(value, dict):
            continue
        amount, currency = value.get("salary_min"), value.get("currency")
        if ((type(amount) is int or (type(amount) is float and math.isfinite(amount))) and amount > 0
                and isinstance(currency, str) and currency.strip().strip('«»"“”').strip().casefold()
                in {"руб.", "руб", "₽", "rub", "rur"}):
            values.add(Decimal(str(amount)))
    # Conflicting usable lower bounds cannot be reduced to a single observation.
    return next(iter(values)) if len(values) == 1 else None


def quartiles(values):
    values = sorted(values)
    result = []
    for fraction in (Decimal(".25"), Decimal(".5"), Decimal(".75")):
        index = (len(values) - 1) * fraction
        left = int(index)
        right = min(left + 1, len(values) - 1)
        result.append(values[left] + (values[right] - values[left]) * (index - left))
    return result


def rubles(value):
    return int(Decimal(value).to_integral_value(rounding=ROUND_HALF_UP))


def vacancies(db, options):
    groups = defaultdict(list)
    for row in records(db, "SRC-093"):
        claims = claims_by_property(row)
        kind, label = claim_group(claims["vacancy_category_context"], city=False)
        offers = [claim["value"] for claim in claims["vacancy_salary_context"]
                  if isinstance(claim.get("value"), dict)]
        raw = dict.fromkeys(f"{offer['salary_min']} {offer.get('currency') or ''}".strip()
                            for offer in offers if offer.get("salary_min") is not None)
        groups[kind, label].append(dict(key=row["key"], version=row["version"], run=row["run"], name=row["name"],
                                       salary=salary_lower(claims["vacancy_salary_context"]), raw=" / ".join(raw)))
    ordered = []
    for (kind, label), rows in groups.items():
        values = [row["salary"] for row in rows if row["salary"] is not None]
        ordered.append(dict(token=label if kind == "named" else "", kind=kind, label=label, total=len(rows),
                            n=len(values), quartiles=quartiles(values) if values else []))
    ordered.sort(key=lambda group: (-group["total"], group["label"], group["kind"]))
    maximum = max((group["quartiles"][-1] for group in ordered if group["n"]), default=Decimal(0))
    scale = ((int(maximum) + 9999) // 10000) * 10000 or 10000
    if scale < maximum:
        scale += 10000
    token = options.get("category")
    selected = next((group for group in ordered if group["token"] == token
                     and group["kind"] == options.get("category_kind", "named")), None)
    matched = groups[selected["kind"], selected["label"]] if selected else []
    return dict(groups=ordered, total=sum(group["total"] for group in ordered), selected=selected,
                listing=page_of(matched, options), scale=scale, axes=[0, scale // 2, scale])


def okved_choice(claims):
    for basis in BASIS:
        field = f"okved_primary_{basis}"
        statements = claims.get(field, [])
        if not statements:
            continue
        codes = {str(c["value"]).strip() for c in statements if c.get("value") is not None}
        code = next(iter(codes)) if len(codes) == 1 else ""
        if not re.fullmatch(r"[0-9]{2}(?:\.[0-9](?:[0-9](?:\.[0-9]{1,2})?)?)?", code):
            return "missing", "", "", set()
        labels = sorted({c["value"].strip() for c in claims.get(field + "_label", [])
                         if isinstance(c.get("value"), str) and c["value"].strip()})
        periods = {c["fact_period"] for c in statements if c.get("fact_period")}
        return basis, code, " / ".join(labels), periods
    return "missing", "", "", set()


def headcount(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        return int(value)
    return None


def headcount_periods(claims):
    periods = defaultdict(set)
    for claim in claims:
        period = str(claim.get("fact_period") or "unknown")
        values = periods[period]
        n = headcount(claim.get("value"))
        if n is not None:
            values.add(n)
    return periods


def headcount_band(values):
    if not values:
        return "missing", None
    if len(values) > 1:
        return "conflict", None
    value = next(iter(values))
    band = next((band for top, band in [(0, "zero"), (5, "small"), (15, "medium"), (50, "large")] if value <= top),
                "largest")
    return band, value


def msp(db, options):
    groups = {}
    subjects = []
    basis_counts = Counter()
    okved_periods = set()
    for row in records(db, "SRC-005"):
        claims = claims_by_property(row)
        basis, code, label, periods = okved_choice(claims)
        industry = code[:2] or "missing"
        name = "Код отсутствует или некорректен" if industry == "missing" else CLASSES.get(industry, f"Класс {industry}")
        group = groups.setdefault(industry, dict(code=industry, label=name, total=0, codes={}, basis=Counter()))
        group["total"] += 1
        group["basis"][basis] += 1
        if code:
            detail = group["codes"].setdefault(code, dict(total=0, labels=set()))
            detail["total"] += 1
            if label:
                detail["labels"].add(label)
        basis_counts[basis] += 1
        okved_periods.update(periods)
        subjects.append(dict(key=row["key"], version=row["version"], run=row["run"], name=row["name"],
                             basis=basis, code=code, industry=industry,
                             headcounts=headcount_periods(claims["annual_average_headcount"])))
    industry = options.get("industry", "")
    scoped = [row for row in subjects if not industry or industry == row["industry"]]
    periods = sorted({period for row in subjects for period in row["headcounts"] if period != "unknown"}, reverse=True)
    if any("unknown" in row["headcounts"] for row in subjects):
        periods.append("unknown")
    period = options.get("period", periods[0] if periods else "")
    bins = {key: [] for key in BANDS}
    for row in scoped:
        band, number = headcount_band(row["headcounts"].get(period, ()))
        bins[band].append(row | {"headcount": number})
    band = options.get("band", "")
    ordered = sorted(groups.values(), key=lambda group: (-group["total"], group["code"]))
    return dict(groups=ordered, total=len(subjects), basis=basis_counts, okved_periods=sorted(okved_periods),
                industry=industry, selected=groups.get(industry), periods=periods, period=period,
                bins={key: len(rows) for key, rows in bins.items()}, scoped=len(scoped),
                usable=len(scoped) - len(bins["missing"]) - len(bins["conflict"]),
                band=band, listing=page_of(bins.get(band, []), options))


def projected_cell(x, y):
    return math.floor(x / GRID_STEP), math.floor(y / GRID_STEP)


def osm_cell(longitude, latitude):
    lat = math.radians(max(-85.05112878, min(85.05112878, latitude)))
    return projected_cell(EARTH_RADIUS * math.radians(longitude), EARTH_RADIUS * math.asinh(math.tan(lat)))


def cell_bounds(x, y):
    def corner(i, j):
        return [math.degrees(math.atan(math.sinh(j * GRID_STEP / EARTH_RADIUS))),
                math.degrees(i * GRID_STEP / EARTH_RADIUS)]
    return [corner(x, y), corner(x + 1, y + 1)]


def concentrations(db, options):
    layer = options.get("layer", "candidates")
    filters, label = OSM_LAYERS[layer]
    chosen = options.get("cell")
    cells = Counter()
    entries = []
    for row in records(db, "SRC-OSM", osm_filter=filters):
        x, y = osm_cell(row["longitude"], row["latitude"])
        cell = f"{x},{y}"
        cells[cell] += 1
        if cell == chosen:
            entries.append(dict(row))
    ordered = [dict(id=cell, total=total, bounds=cell_bounds(*map(int, cell.split(","))))
               for cell, total in sorted(cells.items(), key=lambda item: (-item[1], item[0]))]
    roles = Counter((row["role"] or "Не указано") for row in entries)
    element = next((row for row in entries if row["version"] == options.get("element")), None)
    return dict(layer=layer, label=label, cells=ordered, chosen=chosen, total=sum(cells.values()),
                cell=next((cell for cell in ordered if cell["id"] == chosen), None),
                roles=sorted(roles.items(), key=lambda item: (-item[1], item[0])),
                listing=page_of(entries, options), element=element)


# Each selector is a payload field (@) or a property and a path inside its value.
MATRIX = {
    "SRC-OSM": {
        "identity": [
            ("Тип и ID элемента", ("@key",)),
        ],
        "location": [
            ("Геометрия OSM", ("@geometry",)),
        ],
        "products": [
            ("Тег product", ("@product",)),
        ],
    },
    "SRC-005": {
        "identity": [
            ("ИНН субъекта", ("tax_id",)),
        ],
        "location": [
            ("Место регистрации", ("registered_locality.parts.Наим", "registered_locality.attributes.КодРегион")),
        ],
        "staff": [
            ("Среднесписочная численность", ("annual_average_headcount",)),
        ],
        "products": [
            ("Декларация продукции", ("products_declared.КодПрод", "products_declared.НаимПрод")),
        ],
    },
    "SRC-093": {
        "identity": [
            ("ID объявления", ("@key",)),
            ("Работодатель", ("vacancy_employer_context.name", "vacancy_employer_context.inn",
                              "vacancy_employer_context.ogrn", "vacancy_employer_context.companycode")),
        ],
        "location": [
            ("Адрес вакансии", ("vacancy_address_context.address.location",)),
        ],
        "staff": [
            ("Объявления о спросе", ("@key",)),
            ("Нижняя граница зарплаты в рублях", ("vacancy_salary_context",)),
        ],
    },
    "SRC-002": {
        "identity": [
            ("Карточка каталога", ("@key",)),
        ],
        "location": [
            ("Точка каталога", ("@geometry",)),
            ("Контактный адрес каталога", ("catalog_contact_address",)),
            ("Юридический адрес по каталогу", ("catalog_legal_address",)),
        ],
        "staff": [
            ("Численность по каталогу", ("catalog_headcount_context",)),
        ],
    },
    "SRC-001": {
        "identity": [
            ("Карточка каталога", ("@key",)),
        ],
        "location": [
            ("Метка города", ("catalog_city_label",)),
            ("Контактный адрес каталога", ("catalog_contact_address",)),
        ],
        "staff": [
            ("Численность по каталогу", ("catalog_headcount_context",)),
        ],
    },
    "SRC-004": {
        "identity": [
            ("Упоминание организации или пути", ("@key",)),
        ],
        "location": [
            ("Станция как ориентир", ("railway_station_context",)),
        ],
    },
}


def field_values(value, parts):
    if isinstance(value, list):
        return [leaf for item in value for leaf in field_values(item, parts)]
    if not parts:
        return [value] if isinstance(value, str) and value.strip() else []
    if isinstance(value, dict):
        return field_values(value.get(parts[0]), parts[1:])
    return []


def matrix_matches(row, claims, selectors):
    periods = set()
    for selector in selectors:
        if selector.startswith("@"):
            value = row[selector[1:]]
            if field_values(value, ()):
                periods.add(None)
            continue
        prop, *path = selector.split(".")
        if prop == "vacancy_salary_context":
            if salary_lower(claims[prop]) is not None:
                periods.add(None)
            continue
        for claim in claims[prop]:
            value = claim.get("value")
            found = headcount(value) is not None if prop == "annual_average_headcount" else bool(field_values(value, path))
            if found:
                periods.add(claim.get("fact_period"))
    return periods


def matrix(db, available, question):
    questions = [question] if question else list(QUESTIONS)
    result = []
    for source, mapping in MATRIX.items():
        total = available.get(source, 0)
        cells = {}
        for key in questions:
            cells[key] = [
                dict(label=label, selectors=selectors, count=0,
                     example=None, periods=set())
                for label, selectors in mapping.get(key, [])
            ]
        metrics = [metric for cell in cells.values() for metric in cell]
        if total and metrics:
            for row in records(db, source, matrix_fields=True):
                claims = claims_by_property(row)
                for metric in metrics:
                    periods = matrix_matches(row, claims, metric["selectors"])
                    if periods:
                        metric["count"] += 1
                        metric["periods"].update(periods - {None})
                        if metric["example"] is None:
                            metric["example"] = dict(key=row["key"], version=row["version"], run=row["run"])
                            if metric["selectors"] == ("@product",):
                                metric["example"]["value"] = row["product"]
        result.append(dict(source=source, total=total, cells=cells))
    return dict(rows=result, question=question, questions=questions)
