"""Current Industrials public templates; catalogue statements are not site facts."""

import hashlib
import json
import re
from datetime import datetime
from urllib.parse import urljoin, urlsplit
from .source_slices import EXTRACT
from .store import canonical
from .productcenter_parse import Page, Node, one_text

BASE = "https://industrials.ru"
LIST = BASE + "/zavody/orenburgskaya-oblast"
VERSION = "common-industrials-1"
# shortcut: only current public HTML templates; review selectors after markup changes.


def safe_url(href):
    url = urljoin(BASE, href)
    p = urlsplit(url)
    if p.scheme != "https" or p.netloc != "industrials.ru" or p.query or p.fragment:
        raise ValueError("Only clean same-host HTTPS routes; query pagination is excluded")
    if not (
        p.path in {"/robots.txt", "/rules", "/sitemap.xml"}
        or re.fullmatch(r"/(?:zavody|spisok|producers|proizvoditel)/[^/]+", p.path)
    ):
        raise ValueError("Route outside the bounded source scope")
    return url


def listing(html, url):
    p = Page(html)
    heading = one_text(p.all("h1"))
    if not heading:
        raise ValueError("No listing heading; possible access challenge")
    cards = []
    for node in p.all(cls="item-factory"):
        title = next((n for n in node.walk() if n.has("tit-factory")), None)
        links = [n for n in title.walk() if n.tag == "a"] if title else []
        if not links:
            continue  # Empty ad slots are not company records.
        link = links[0]
        card_url = safe_url(link.attrs["href"])
        if not re.fullmatch(r"/(?:producers|proizvoditel)/[^/]+", urlsplit(card_url).path):
            raise ValueError("Unexpected company URL")
        cards.append(
            dict(
                url=card_url,
                name=link.text(),
                locality_label=one_text([n for n in node.walk() if n.has("obl")]),
                category_label=one_text([n for n in node.walk() if n.has("manuf")]),
                description=[n.text() for n in node.walk() if n.tag == "p" and n.text()],
                listing_url=url,
            )
        )
    if not cards:
        raise ValueError("No company cards; possible denial or template change")
    count = re.search(r"Найдено предприятий\s*([0-9]+)", p.root.text())
    branches = []
    if url == LIST:
        branches = sorted(
            {
                safe_url(n.attrs["href"])
                for folder in p.all(cls="list-folders")
                for n in folder.walk()
                if n.tag == "a"
            }
        )
    excluded = [urljoin(url, n.attrs["href"]) for n in p.all("a") if "?page=" in n.attrs.get("href", "")]
    return dict(
        url=url,
        heading=heading,
        publisher_declared_count=int(count.group(1)) if count else None,
        cards=cards,
        linked_branches=branches,
        excluded_pagination=sorted(set(excluded)),
    )


def detail(html, url):
    p = Page(html)
    about = next((n for n in p.all() if n.attrs.get("id") == "about"), None)
    if about is None or not p.all("h1"):
        raise ValueError("No public company body; possible challenge/template change")
    canonical_url = next(
        (n.attrs.get("href") for n in p.all("link") if n.attrs.get("rel") == "canonical"), None
    )
    if canonical_url and safe_url(canonical_url) != url:
        raise ValueError("Canonical URL differs from requested alias; review")
    settings = []
    for node in p.all("script"):
        if node.attrs.get("data-drupal-selector") == "drupal-settings-json":
            settings.append(json.loads("".join(c for c in node.children if isinstance(c, str))))
    paths = {r.get("path", {}).get("currentPath") for r in settings}
    if len(paths) != 1 or not re.fullmatch(r"node/[0-9]+", next(iter(paths)) or ""):
        raise ValueError("No unique CMS node identity")
    node_id = next(iter(paths)).split("/")[1]
    paragraphs = []
    for child in about.children:
        if isinstance(child, Node) and child.tag in {"p", "ul", "ol"}:
            paragraphs.extend(n.text() for n in child.walk() if n.tag in {"p", "li"} and n.text())
    fields = []
    for section in ["requisites", "contacts"]:
        block = next((n for n in about.walk() if n.attrs.get("id") == section), None)
        if block is None:
            continue
        for n in block.walk():
            if n.tag != "li":
                continue
            spans = [c for c in n.children if isinstance(c, Node) and c.tag == "span"]
            if len(spans) >= 2:
                fields.append(
                    dict(
                        section=section,
                        label=spans[0].text(),
                        value=spans[1].text(),
                        source_class=n.attrs.get("class"),
                    )
                )
    updated = next(
        (n.text() for n in about.walk() if n.has("data") and "Обновление данных:" in n.text()), None
    )
    return dict(
        node_id=node_id,
        canonical_url=canonical_url,
        name=one_text(p.all("h1")),
        description_paragraphs=paragraphs,
        fields=fields,
        publisher_update_label=updated,
        cms_path=next(iter(paths)),
    )


def normalize(raw, line):
    full = raw["detail"]
    url = raw["url"]
    key = "node:" + full["node_id"]
    claims = []

    def claim(prop, value, semantic, evidence, raw_value=None):
        if value is None or value == "" or value == []:
            return
        claims.append(
            dict(
                property=prop,
                value=value,
                raw_value=value if raw_value is None else raw_value,
                semantic_type=semantic,
                unit=None,
                fact_period=None,
                evidence=evidence,
            )
        )

    def listing_claim(prop, field, semantic):
        values = []
        proofs = []
        for item in raw["listing_occurrences"]:
            value = item["listing"].get(field)
            if value and value not in values:
                values.append(value)
            response = item["response"]
            proofs.append(
                {
                    "path": response["path"],
                    "sha256": response["sha256"],
                    "locator": '.item-factory:has(a[href="'
                    + urlsplit(url).path
                    + '"]) '
                    + {"locality_label": ".obl", "category_label": ".manuf"}[field],
                }
            )
        claim(prop, values, semantic, proofs)

    listing_claim("catalog_city_label", "locality_label", "catalog_geography_labels_not_verified_site")
    listing_claim("catalog_category_label", "category_label", "catalog_categories_not_verified_products")
    response = raw["detail_response"]

    def proof(locator):
        return {"path": response["path"], "sha256": response["sha256"], "locator": locator}

    paragraphs = full["description_paragraphs"]
    claim(
        "catalog_description",
        paragraphs,
        "catalog_self_description_unverified",
        proof("#about > :is(p,ul,ol)"),
    )
    claim(
        "catalog_numeric_context",
        [t for t in paragraphs if re.search(r"[0-9]|мощност|професси|персонал|работник|сотрудник", t, re.I)],
        "unclassified_numeric_workforce_output_plan_context",
        proof("#about > :is(p,ul,ol)"),
    )
    for field in full["fields"]:
        label, value = field["label"], field["value"]
        classes = (field.get("source_class") or "").split()
        locator = (
            "#"
            + field["section"]
            + " li"
            + ("." + classes[0] if classes else "")
            + "; first span="
            + label
            + "; value=second span"
        )
        ev = proof(locator)
        if label == "Адрес" and field["section"] == "contacts":
            claim("catalog_contact_address", value, "contact_address_claim_unverified", ev)
        elif label == "Юридический адрес":
            claim("catalog_legal_address", value, "legal_address_claim_unverified", ev)
        elif label == "Кол-во работников":
            claim("catalog_headcount_context", value, "headcount_unknown_period_scope_not_professions", ev)
        elif label == "ИНН" and re.fullmatch(r"[0-9]{10}|[0-9]{12}", value):
            claim("tax_id", value, "catalog_tax_id_unverified", ev)
        elif label == "ОГРН" and re.fullmatch(r"[0-9]{13}|[0-9]{15}", value):
            claim("registration_number", value, "catalog_registration_id_unverified", ev)
        else:
            claim("catalog_field:" + label, value, "catalog_field_unclassified", ev)
    label = full.get("publisher_update_label")
    if label:
        match = re.search(r"([0-9]{2}\.[0-9]{2}\.[0-9]{4})", label)
        date = None
        if match:
            try:
                date = datetime.strptime(match.group(1), "%d.%m.%Y").date().isoformat()
            except ValueError:
                pass
        claim(
            "catalog_update_context",
            {"raw_label": label, "date": date},
            "publisher_card_update_label_not_fact_period",
            proof(".panel-info .data"),
        )
    text = canonical(raw)
    return dict(
        source_id="SRC-001",
        source_key=key,
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        normalizer=VERSION,
        source_version=response["retrieved_at"][:10],
        region_code="RU-ORE",
        entity_kind="catalog_entry",
        role="manufacturer_catalog_claim",
        display_name=full["name"],
        site_candidate=0,
        longitude=None,
        latitude=None,
        geometry_json="null",
        claims_json=canonical(claims),
        raw_json=text,
        evidence_path=EXTRACT,
        evidence_line=line,
        source_url=url,
        source_locator=full["cms_path"],
        acquired_at=response["retrieved_at"],
        data_until=None,
        fact_period=None,
    )
