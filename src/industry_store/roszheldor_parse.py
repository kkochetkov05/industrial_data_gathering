"""Extract the fixed historical railway passport with coordinate evidence."""

import hashlib
import re
import xml.etree.ElementTree as ET
from decimal import Decimal

from .source_slices import EXTRACT
from .store import canonical

URL = "https://rlw.gov.ru/storage/document/document_file/2024-10/22/orenburgskaa-oblast.pdf"
PDF_SHA = "e2e26aad1d452f4df5bdc15f169fbccc68c4878c226760ff184de43a27aa602c"
VERSION = "common-roszheldor-1"
NS = {"x": "http://www.w3.org/1999/xhtml"}
PAGE_ROWS = {4: 15, 18: 26, 19: 25, 20: 24, 21: 26, 22: 26, 23: 25, 24: 22, 25: 13, 26: 14}


def text(words):
    return " ".join(w["text"] for w in sorted(words, key=lambda w: (round(w["y"] / 3), w["x"])))


def extract(path):
    pages = ET.parse(path).findall(".//x:page", NS)
    if len(pages) != 26:
        raise ValueError("Expected the saved 26-page passport")
    output = []
    for page_number, expected in PAGE_ROWS.items():
        words = [
            dict(
                text=w.text or "",
                x=float(w.attrib["xMin"]),
                y=float(w.attrib["yMin"]),
                right=float(w.attrib["xMax"]),
                bottom=float(w.attrib["yMax"]),
            )
            for w in pages[page_number - 1].findall(".//x:word", NS)
        ]
        if page_number == 4:
            anchors = sorted([w["y"] for w in words if w["x"] < 50 and w["y"] > 115])
        else:
            anchors = sorted(
                {
                    w["y"]
                    for w in words
                    if w["x"] > 785 and 82 < w["y"] < 520 and re.fullmatch(r"\d+(?:,\d+)?", w["text"])
                }
            )
        if len(anchors) != expected:
            raise ValueError(
                f"На странице {page_number} извлечено строк: {len(anchors)}, ожидается {expected}."
            )
        previous = 110 if page_number == 4 else 80
        for number, y in enumerate(anchors, 1):
            if page_number == 4:
                upper = anchors[number] - 5 if number < len(anchors) else 530
                selected = [w for w in words if y - 5 <= w["y"] < upper]
            else:
                selected = [w for w in words if previous <= w["y"] < y + 10]
            bounds = [344] if page_number == 4 else [175, 595, 785]
            columns = [[] for _ in range(len(bounds) + 1)]
            for word in selected:
                column = sum((word["x"] + word["right"]) / 2 >= edge for edge in bounds)
                columns[column].append(word)
            cells = [text(column) for column in columns]
            if not cells[0] or not cells[1] and page_number != 4:
                raise ValueError(f"Empty identity {page_number}:{number}")
            row = dict(page=page_number, row=number, cells=cells, words=selected)
            if page_number != 4:
                # shortcut: the passport has no length unit; preserve the decimal without conversion.
                numeric = cells[3].strip().rstrip(".").strip()
                if not re.fullmatch(r"\d+(?:,\d+)?", numeric):
                    raise ValueError(f"Ambiguous length {page_number}:{number}: {cells[3]}")
                row["length_decimal"] = str(Decimal(numeric.replace(",", ".")))
            output.append(row)
            previous = y + 10
    return output


def normalize(row, line, acquired_at, original):
    page = row["page"]
    cells = row["cells"]
    evidence = dict(
        artifact=original, sha256=PDF_SHA, page=page, row=row["row"], word_coordinates=row["words"]
    )
    claims = []

    def claim(prop, value, raw=None):
        claims.append(
            dict(
                property=prop,
                value=value,
                raw_value=value if raw is None else raw,
                semantic_type="railway_document_statement",
                unit=None,
                fact_period=None,
                evidence=evidence,
            )
        )

    if page == 4:
        kind = "organization_mention"
        role = "railway_related_organization_mention"
        name = cells[0]
        claim("railway_activity_context", cells[1] or None)
    else:
        kind = "railway_track_mention"
        role = "non_public_railway_track_mention"
        name = cells[1]
        claim("railway_station_context", cells[0])
        claim("railway_track_name_raw", cells[1])
        claim("railway_relationship_context", cells[2] or None)
        claim("railway_track_length_unknown_unit", row["length_decimal"], cells[3])
    locator = f'PDF page {page}, table row {row["row"]}'
    return dict(
        source_id="SRC-004",
        source_key=f'page:{page}:row:{row["row"]}',
        content_sha256=hashlib.sha256(canonical(row).encode()).hexdigest(),
        normalizer=VERSION,
        source_version=PDF_SHA,
        region_code="RU-ORE",
        entity_kind=kind,
        role=role,
        display_name=name,
        site_candidate=0,
        longitude=None,
        latitude=None,
        geometry_json="null",
        claims_json=canonical(claims),
        raw_json=canonical(row),
        evidence_path=EXTRACT,
        evidence_line=line,
        source_url=URL,
        source_locator=locator,
        acquired_at=acquired_at,
        data_until=None,
        fact_period=None,
    )
