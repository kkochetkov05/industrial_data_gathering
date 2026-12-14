"""Parse the public ProductCenter listing/card templates, preserving source claims."""

import hashlib
import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .source_slices import EXTRACT
from .store import canonical

BASE = "https://productcenter.ru"
LIST = BASE + "/producers/r-orienburgskaia-obl-197"
VERSION = "common-productcenter-1"
# shortcut: current public listing/card templates only; review selectors when markup changes.
VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


class Node:
    def __init__(self, tag, attrs=()):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.walk()

    def has(self, name):
        return name in self.attrs.get("class", "").split()

    def text(self):
        if self.tag in {"script", "style", "noscript"}:
            return ""
        return " ".join(" ".join(c.text() if isinstance(c, Node) else c for c in self.children).split())


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = Node("root")
        self.stack = [self.root]
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)

    def all(self, tag=None, cls=None):
        return [n for n in self.root.walk() if (tag is None or n.tag == tag) and (cls is None or n.has(cls))]


def one_text(nodes):
    return nodes[0].text() if nodes else None


def safe_url(href):
    url = urljoin(BASE, href)
    if urlsplit(url).scheme != "https" or urlsplit(url).netloc != "productcenter.ru":
        raise ValueError("External/non-HTTPS URL is outside this collector")
    return url


def listing(html, url):
    page = Page(html)
    title = one_text(page.all("title")) or ""
    if one_text(page.all("h1")) != "Производители Оренбургской области":
        raise ValueError("Not the expected regional listing (or an access challenge)")
    cards = []
    for node in page.all(cls="card_item"):
        if not node.has("firm"):
            continue
        links = [
            n
            for n in node.walk()
            if n.tag == "a" and re.match(r"^/producers/[0-9]+/", n.attrs.get("href", ""))
        ]
        if not links:
            raise ValueError("Listing card has no stable producer URL")
        link = next((n for n in links if n.has("link")), links[0])
        producer = re.match(r"^/producers/([0-9]+)/", link.attrs["href"]).group(1)
        observed_ids = {
            n.attrs["data-item-id"]
            for n in node.walk()
            if n.attrs.get("data-item-type") == "1" and n.attrs.get("data-item-id")
        }
        if observed_ids and observed_ids != {producer}:
            raise ValueError("Listing identity conflict")
        category = next((n.attrs.get("title") for n in node.walk() if n.has("ii_category")), None)
        cards.append(
            dict(
                producer_id=producer,
                url=safe_url(link.attrs["href"]),
                name=link.text(),
                city=one_text([n for n in node.walk() if n.has("ii_city")]),
                category_label_raw=category,
                description=one_text([n for n in node.walk() if n.has("item_descriptor")]),
                listing_url=url,
            )
        )
    if not cards or len({r["producer_id"] for r in cards}) != len(cards):
        raise ValueError("Empty or duplicate listing cards")
    pages = sorted(
        {
            safe_url(n.attrs["href"])
            for node in page.all(cls="page_links")
            for n in node.walk()
            if n.tag == "a"
            and re.fullmatch(r"/producers/r-orienburgskaia-obl-197(?:/page-[0-9]+)?", n.attrs.get("href", ""))
        }
    )
    count = re.search(r"([0-9]+) производствен", title)
    return dict(
        cards=cards, pages=pages, title=title, publisher_declared_count=int(count.group(1)) if count else None
    )


def detail(html, producer_id):
    page = Page(html)
    main = page.all(cls="iv_content")
    if not main or not page.all("h1"):
        raise ValueError("No public company card, possibly denial/challenge")
    ids = {
        n.attrs["data-item-id"]
        for n in main[0].walk()
        if n.attrs.get("data-item-type") == "1" and n.attrs.get("data-item-id")
    }
    if ids != {producer_id}:
        raise ValueError("Company card identity mismatch")
    descriptions = page.all(cls="tc_description")
    about = next((n for n in descriptions[0].walk() if n.has("iv_text")), None) if descriptions else None
    paragraphs = [n.text() for n in about.walk() if n.tag in {"p", "li"} and n.text()] if about else []
    contact = page.all(cls="contact_information")
    tables = []
    for node in contact[0].walk() if contact else []:
        if node.tag != "table":
            continue
        fields = []
        for tr in node.walk():
            if tr.tag != "tr":
                continue
            cells = [n for n in tr.children if isinstance(n, Node) and n.tag in {"td", "th"}]
            if len(cells) >= 2:
                fields.append({"label": cells[0].text(), "value": cells[1].text()})
        tables.append(
            {"kind": "company_data" if node.has("company_data") else "contact_information", "fields": fields}
        )
    ld = []
    for node in page.all("script"):
        if node.attrs.get("type") == "application/ld+json":
            try:
                ld.append(json.loads("".join(c for c in node.children if isinstance(c, str))))
            except ValueError:
                ld.append({"unparsed_jsonld": "".join(c for c in node.children if isinstance(c, str))})
    point = re.search(
        r"geometry:\s*\{\s*type:\s*[\'\"]Point[\'\"],\s*coordinates:\s*\[\s*(-?[0-9.]+)\s*,\s*(-?[0-9.]+)\s*\]",
        html,
    )
    return dict(
        name=one_text(page.all("h1")),
        city_label=one_text(page.all(cls="from_producer")),
        description_paragraphs=paragraphs,
        contact_tables=tables,
        jsonld=ld,
        map_point_yandex_raw=list(point.groups()) if point else None,
    )


def map_geometry(html, point):
    if not point or "api-maps.yandex.ru/2.1/" not in html:
        return None
    configured = re.findall(r"coordorder=([^&\s\"\'<>]+)", html)
    if len(set(configured)) > 1 or not set(configured) <= {"latlong", "longlat"}:
        return None
    try:
        first, second = map(float, point)
    except (ValueError, TypeError):
        return None
    lat, lon = (second, first) if configured and configured[0] == "longlat" else (first, second)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return {"type": "Point", "coordinates": [lon, lat]}


def normalize(raw, line, html):
    card = raw["listing"]
    producer = card["producer_id"]
    if not re.fullmatch(r"[0-9]+", producer):
        raise ValueError("Invalid producer ID")
    if not re.match(r"^https://productcenter\.ru/producers/" + producer + r"/", card["url"]):
        raise ValueError("Identity and URL disagree")
    full = raw.get("detail")
    claims = []
    snapshot = raw["detail_response"] if full else raw["listing_response"]

    def claim(key, value, semantic, locator, raw_value=None, origin=None):
        if value is not None and value != "" and value != []:
            proof = origin or snapshot
            claims.append(
                dict(
                    property=key,
                    value=value,
                    raw_value=value if raw_value is None else raw_value,
                    semantic_type=semantic,
                    unit=None,
                    fact_period=None,
                    evidence={"path": proof["path"], "sha256": proof["sha256"], "locator": locator},
                )
            )

    claim(
        "catalog_city_label",
        card.get("city"),
        "catalog_geography_label_not_verified_site",
        ".ii_city",
        origin=raw["listing_response"],
    )
    claim(
        "catalog_category_label",
        card.get("category_label_raw"),
        "catalog_category_not_verified_product",
        ".ii_category@title",
        origin=raw["listing_response"],
    )
    if full:
        claim(
            "catalog_description",
            full["description_paragraphs"],
            "catalog_self_description_unverified",
            ".tc_description .iv_text p,li",
        )
        numeric = [
            t
            for t in full["description_paragraphs"]
            if re.search(r"[0-9]|мощност|професси|сотрудник|персонал|шве[йяи]", t, re.I)
        ]
        claim(
            "catalog_numeric_context",
            numeric,
            "unclassified_numeric_workforce_product_plan_context",
            ".tc_description .iv_text p,li",
        )
        for table in full["contact_tables"]:
            for field in table["fields"]:
                label, value = field["label"], field["value"]
                locator = "." + table["kind"] + " tr[label=" + label + "]"
                if label == "Адрес":
                    claim("catalog_contact_address", value, "contact_address_claim_unverified", locator)
                elif label == "Юридический адрес":
                    claim("catalog_legal_address", value, "legal_address_claim_unverified", locator)
                elif label == "Сотрудники":
                    claim(
                        "catalog_headcount_context",
                        value,
                        "headcount_label_unknown_scope_period_not_professions",
                        locator,
                    )
                elif label == "Дата ликвидации":
                    claim(
                        "catalog_legal_status_context",
                        {"label": label, "value": value},
                        "legal_status_statement_unverified_not_site_activity",
                        locator,
                    )
                elif label == "ИНН" and re.fullmatch(r"[0-9]{10}|[0-9]{12}", value):
                    claim("tax_id", value, "catalog_tax_id_unverified", locator)
                elif label == "ОГРН" and re.fullmatch(r"[0-9]{13}|[0-9]{15}", value):
                    claim("registration_number", value, "catalog_registration_id_unverified", locator)
                else:
                    claim("catalog_field:" + label, value, "catalog_field_unclassified", locator)
    else:
        claim(
            "catalog_description",
            card.get("description"),
            "truncated_listing_description_unverified",
            ".item_descriptor",
        )
    mapraw = full.get("map_point_yandex_raw") if full else None
    claim(
        "catalog_map_coordinates_raw",
        mapraw,
        "yandex_map_point_raw_axis_order_preserved",
        "script geometry.Point.coordinates",
    )
    geometry = map_geometry(html, mapraw)
    claim(
        "catalog_map_point",
        geometry,
        "catalog_map_location_unverified_contact_or_company_scope",
        "script geometry.Point.coordinates; Yandex 2.1 latlong default → GeoJSON lon,lat",
    )
    text = canonical(raw)
    return dict(
        source_id="SRC-002",
        source_key="producer:" + producer,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        normalizer=VERSION,
        source_version=raw["collection_client_date"],
        region_code="RU-ORE",
        entity_kind="catalog_entry",
        role="manufacturer_catalog_claim",
        display_name=full["name"] if full else card["name"],
        site_candidate=0,
        longitude=geometry["coordinates"][0] if geometry else None,
        latitude=geometry["coordinates"][1] if geometry else None,
        geometry_json=canonical(geometry),
        claims_json=canonical(claims),
        raw_json=text,
        evidence_path=EXTRACT,
        evidence_line=line,
        source_url=card["url"],
        source_locator="producer/" + producer,
        acquired_at=(
            snapshot["retrieved_at"][:10] if snapshot.get("retrieved_at_basis") else snapshot["retrieved_at"]
        ),
        data_until=None,
        fact_period=None,
    )
