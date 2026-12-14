"""Portable ZIPs made from the reviewed outputs of the historical adapters."""
import hashlib
import json
import re
from datetime import datetime, timezone
from zipfile import ZipFile

from .package import check, valid_geometry
from .store import canonical

MIB = 1024 ** 2
MAX_ZIP = 64 * MIB
MAX_RAW = 192 * MIB
RECORDS = "records.jsonl"
EXTRACT = "evidence/rows.jsonl"
MANIFEST = "manifest.json"
MEMBER = re.compile(r"(?:manifest\.json|records\.jsonl|evidence/(?:rows\.jsonl|[a-f0-9]{64}\.(?:html|pdf)|page-[0-9]{3}\.json))\Z")
FORMATS = {
    "SRC-005": ("msp", "Субъект реестра", {
        "legal_entity": "Юридическое лицо", "individual_entrepreneur": "ИП",
        "peasant_farm_head": "Глава КФХ"}),
    "SRC-002": ("productcenter", "Карточка каталога", {}),
    "SRC-001": ("industrials", "Карточка каталога", {}),
    "SRC-004": ("roszheldor", "Строка документа", {
        "organization_mention": "Упоминание организации", "railway_track_mention": "Строка пути"}),
    "SRC-093": ("trudvsem", "Вакансия", {}),
}
LABELS = {
    "SRC-OSM": "OpenStreetMap (OSM)", "SRC-005": "Реестр МСП", "SRC-002": "ProductCenter",
    "SRC-001": "Industrials", "SRC-004": "Росжелдор", "SRC-093": "Работа России",
}


def observed_at(value):
    check(isinstance(value, str), "Укажите дату наблюдения.")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        check(len(value) == 10, "Для времени получения требуется часовой пояс.")
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def metadata(data):
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def read_slice(path, raw, source):
    with ZipFile(path) as archive:
        members = archive.infolist()
        names = {m.filename for m in members}
        check(2 <= len(members) <= 1024 and len(members) == len(names)
              and {MANIFEST, RECORDS} <= names, "Отсутствуют обязательные файлы или повторено имя.")
        check(sum(m.file_size for m in members) <= MAX_RAW, "Распакованный пакет превышает 192 МиБ.")
        for member in members:
            check(MEMBER.fullmatch(member.filename) and member.orig_filename == member.filename
                  and member.external_attr >> 28 in (0, 8), "Недопустимый путь или тип файла в архиве.")
        check(archive.getinfo(MANIFEST).file_size <= MIB, "Слишком большой манифест.")
        manifest = json.loads(archive.read(MANIFEST))
        count = manifest.get("record_count")
        check(type(manifest.get("format")) is int and manifest["format"] == 1
              and manifest.get("source") == source and type(count) is int and count >= 0,
              f"Требуется пакет {source}/1 с числом записей.")
        date = observed_at(manifest["acquired_at"])
        files = manifest["files"]
        check(isinstance(files, dict) and set(files) == names - {MANIFEST},
              "Состав архива отличается от манифеста.")
        for name, info in files.items():
            check(type(info.get("bytes")) is int and info["bytes"] == archive.getinfo(name).file_size,
                  "Размер файла отличается от манифеста.")
            target = raw / name
            target.parent.mkdir(exist_ok=True)
            digest = hashlib.sha256()
            with archive.open(name) as incoming, target.open("xb") as outgoing:
                while chunk := incoming.read(65536):
                    digest.update(chunk)
                    outgoing.write(chunk)
            check(digest.hexdigest() == info.get("sha256"), "SHA-256 файла отличается от манифеста.")
        (raw.parent / MANIFEST).write_text(canonical(manifest), encoding="utf-8")
    expected = None
    if source == "SRC-093":
        from .trudvsem import validate_saved_pass

        expected = validate_saved_pass(raw, files, manifest)
        check(len(expected) == count, "Из пакета пропущены промышленные вакансии.")
    return date, files, slice_rows(raw, source, files, count, date, expected), count


def slice_rows(raw, source, files, count, date, expected):
    keys = set()
    evidence = (raw / EXTRACT).read_bytes().split(b"\n") if EXTRACT in files else []
    with (raw / RECORDS).open(encoding="utf-8") as records:
        for index, line in enumerate(records, 1):
            check(index <= count, "Строк больше, чем указано в манифесте.")
            row = json.loads(line)
            proof = json.loads(row["raw_json"])
            key = row["source_key"]
            check(row["source_id"] == source and row["normalizer"] == f"common-{FORMATS[source][0]}-1"
                  and row["region_code"] == "RU-ORE" and row["site_candidate"] == 0
                  and isinstance(key, str) and 0 < len(key) <= 500 and key not in keys
                  and isinstance(row["source_locator"], str) and bool(row["source_locator"])
                  and observed_at(row["acquired_at"]) <= date,
                  f"Строка {index}: несогласованные поля источника.")
            check(metadata(canonical(proof).encode())["sha256"] == row["content_sha256"],
                  f"Строка {index}: исходное содержимое не соответствует SHA-256.")
            geometry = json.loads(row["geometry_json"])
            check(valid_geometry(geometry) and (geometry is None or (
                source == "SRC-002" and geometry["type"] == "Point"
                and geometry["coordinates"] == [row["longitude"], row["latitude"]]
            )), "Недопустимая геометрия для формата источника.")
            refs = row["originals"]
            check(isinstance(refs, list) and all(ref in files and ref.startswith("evidence/") for ref in refs),
                  "Отсутствует оригинал доказательства.")
            if source == "SRC-093":
                from .trudvsem import validate_vacancy

                validate_vacancy(row, proof, expected)
            else:
                number = row["evidence_line"]
                check(row["evidence_path"] == EXTRACT and type(number) is int and 1 <= number <= len(evidence)
                      and json.loads(evidence[number - 1]) == proof, "Строка доказательства не соответствует записи.")
                validate_historical(row, proof, files)
                if source == "SRC-002":
                    coordinates = productcenter_coordinates(raw, proof.get("detail"), proof.get("detail_response"))
                    expected_geometry = None if coordinates is None else {"type": "Point", "coordinates": coordinates}
                    check(geometry == expected_geometry
                          and [row["longitude"], row["latitude"]] == (coordinates or [None, None]),
                          f"Координаты ProductCenter для {key} расходятся с сохранённой HTML-карточкой.")
            claims = json.loads(row["claims_json"])
            check(isinstance(claims, list) and all(isinstance(item, dict) and isinstance(item.get("property"), str)
                                                   for item in claims), "Некорректный список утверждений.")
            keys.add(key)
            yield row
    check(len(keys) == count, "Строк меньше, чем указано в манифесте.")


def validate_historical(row, proof, files):
    from xml.etree import ElementTree

    key, kind, source = (row[k] for k in ("source_key", "entity_kind", "source_id"))
    originals = row["originals"]
    if source == "SRC-005":
        doc = ElementTree.fromstring(proof["document_xml"])
        locality = doc.find("СведМН")
        entity = doc.find("ОргВклМСП")
        subject = doc.get("ВидСубМСП")
        kind_expected = {"1": "legal_entity", "2": "individual_entrepreneur", "3": "peasant_farm_head"}.get(subject)
        identity = "ul:" + entity.attrib["ОГРН"] if entity is not None else "ip:" + doc.find("ИПВклМСП").attrib["ОГРНИП"]
        codes = [item.get("КодОКВЭД", "")[:2] for tag in ("СвОКВЭД", "СвОКВЭДотч")
                 for item in doc.findall(tag + "/СвОКВЭДОсн")]
        check(locality is not None and locality.get("КодРегион") == "56" and kind == kind_expected
              and key == identity and doc.get("ИдДок") and row["source_locator"] ==
              proof["member"] + '#Документ[@ИдДок="' + doc.attrib["ИдДок"] + '"]'
              and any(c.isdigit() and (5 <= int(c) <= 33 or 35 <= int(c) <= 39) for c in codes),
              "XML МСП не соответствует субъекту, локатору или региональному и отраслевому отбору.")
    elif source == "SRC-004":
        page, number = proof["page"], proof["row"]
        role = "organization_mention" if page == 4 else "railway_track_mention"
        check(type(number) is int and number > 0 and page in (4, *range(18, 27)) and kind == role
              and key == f"page:{page}:row:{number}" and row["source_locator"] == f"PDF page {page}, table row {number}"
              and len(originals) == 1 and originals[0].endswith(".pdf")
              and files[originals[0]]["sha256"] == row["source_version"],
              "Строка Росжелдора не соответствует таблице, ключу или PDF.")
    else:
        from urllib.parse import urlsplit

        detail = proof.get("detail")
        if source == "SRC-002":
            url = proof["listing"]["url"]
            producer = proof["listing"]["producer_id"]
            expected = "producer:" + producer
            primary = proof["detail_response"] if detail else proof["listing_response"]
            check(re.fullmatch(r"[0-9]+", producer) and urlsplit(url).path.startswith(f"/producers/{producer}/")
                  and row["source_locator"] == f"producer/{producer}", "Несогласованный ключ ProductCenter.")
            domain = "productcenter.ru"
        else:
            url = proof["url"]
            expected = "node:" + detail["node_id"] if detail else "path:" + urlsplit(url).path
            primary = proof["detail_response"] if detail else proof["listing_occurrences"][0]["response"]
            domain = "industrials.ru"
        check(kind == "catalog_entry" and key == expected and row["source_url"] == url
              and urlsplit(url).scheme == "https" and urlsplit(url).hostname == domain
              and f"evidence/{primary['sha256']}.html" in originals,
              "Карточка каталога не соответствует ключу, URL или сохранённой HTML-странице.")


def productcenter_coordinates(raw, detail, response):
    if not detail:
        return None
    html = (raw / f"evidence/{response['sha256']}.html").read_text(encoding="utf-8")
    # Keep the first marker and Yandex 2.1 axis rules from the historical normalizer.
    point = re.search(
        r"""geometry:\s*\{\s*type:\s*['"]Point['"],\s*coordinates:\s*\[\s*(-?[0-9.]+)\s*,\s*(-?[0-9.]+)\s*\]""",
        html,
    )
    if point is None or "api-maps.yandex.ru/2.1/" not in html:
        return None
    orders = set(re.findall(r"""coordorder=([^&\s"'<>]+)""", html))
    if len(orders) > 1 or orders - {"latlong", "longlat"}:
        return None
    try:
        first, second = map(float, point.groups())
    except ValueError:
        return None
    lat, lon = (second, first) if orders == {"longlat"} else (first, second)
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return [lon, lat]
    return None
