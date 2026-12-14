"""Install the public FNS archive and stream region 56 through the accepted MSP rules."""

import hashlib
import re
from datetime import datetime
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from .package import PackageError, check
from .package_sources import publish_install, write_slice
from .progress import ImportProgress
from .source_download import download, small_response
from .source_slices import EXTRACT, MAX_RAW
from .store import canonical

PASSPORT = "https://www.nalog.gov.ru/opendata/7707329152-rsmp/"
ARCHIVE = re.compile(
    r"https://file\.nalog\.ru/opendata/7707329152-rsmp/data-([0-9]{8})-structure-[0-9]{8}\.zip"
)
VERSION = "common-msp-1"
GIB = 1024**3


def iso(value):
    return datetime.strptime(value, "%d.%m.%Y").date().isoformat()


def main_codes(document):
    result = {}
    for kind, tag in [("declared", "СвОКВЭД"), ("reported", "СвОКВЭДотч")]:
        node = document.find(tag + "/СвОКВЭДОсн")
        if node is not None:
            result[kind] = dict(node.attrib)
    return result


def industrial(code):
    if code.get("ВерсОКВЭД") != "2014":
        return False
    text = code.get("КодОКВЭД", "")
    if not re.fullmatch(r"[0-9]{2}(?:\.[0-9]{1,2}){0,2}", text):
        return False
    division = int(text[:2])
    return 5 <= division <= 33 or 35 <= division <= 39


def normalize_document(document, raw, line, acquired_at, release, url):
    attrs = document.attrib
    if iso(attrs["ДатаСост"]) != release:
        raise ValueError("Unexpected record as-of date")
    locality = document.find("СведМН")
    if locality is None or locality.get("КодРегион") != "56":
        raise ValueError("Record is not registered in region 56")
    ul, ip = document.find("ОргВклМСП"), document.find("ИПВклМСП")
    if (ul is None) == (ip is None):
        raise ValueError("Expected exactly one UL or IP identity")
    if ul is not None:
        identity = ul.attrib
        inn = identity["ИННЮЛ"]
        ogrn = identity["ОГРН"]
        name = identity.get("НаимОрг")
        key = "ul:" + ogrn
        lengths = (10, 13)
        subjects = {"1"}
        entity_kind = "legal_entity"
    else:
        identity = ip.attrib
        inn = identity["ИННФЛ"]
        ogrn = identity["ОГРНИП"]
        person = ip.find("ФИОИП")
        name = (
            " ".join(person.get(k, "") for k in ["Фамилия", "Имя", "Отчество"]).strip()
            if person is not None
            else None
        )
        key = "ip:" + ogrn
        lengths = (12, 15)
        subjects = {"2", "3"}
        entity_kind = "peasant_farm_head" if attrs["ВидСубМСП"] == "3" else "individual_entrepreneur"
    if not (
        inn.isascii()
        and inn.isdigit()
        and len(inn) == lengths[0]
        and ogrn.isascii()
        and ogrn.isdigit()
        and len(ogrn) == lengths[1]
    ):
        raise ValueError("Invalid identifier shape; source values retained in regional originals")
    if attrs["ВидСубМСП"] not in subjects or not attrs.get("ИдДок"):
        raise ValueError("Subject type conflicts with identity or document ID absent")
    codes = main_codes(document)
    matches = [kind for kind, code in codes.items() if industrial(code)]
    if not matches:
        raise ValueError("Not a primary-industry candidate")
    locator = raw["member"] + '#Документ[@ИдДок="' + attrs["ИдДок"] + '"]'
    claims = []

    def claim(property, value, raw_value, semantic, evidence, period=release, unit=None, **extra):
        claims.append(
            dict(
                property=property,
                value=value,
                raw_value=raw_value,
                semantic_type=semantic,
                fact_period=period,
                unit=unit,
                evidence=locator + "/" + evidence,
                **extra,
            )
        )

    claim(
        "tax_id",
        inn,
        inn,
        "taxpayer_identifier",
        ("ОргВклМСП/@ИННЮЛ" if ul is not None else "ИПВклМСП/@ИННФЛ"),
    )
    claim(
        "registration_number",
        ogrn,
        ogrn,
        "legal_registration_identifier",
        ("ОргВклМСП/@ОГРН" if ul is not None else "ИПВклМСП/@ОГРНИП"),
    )
    if name:
        claim(
            "registered_name",
            name,
            dict(ul.attrib) if ul is not None else ET.tostring(ip, encoding="unicode"),
            "registered_entity_name",
            "ОргВклМСП" if ul is not None else "ИПВклМСП/ФИОИП",
        )
    for kind, code in codes.items():
        tag = "СвОКВЭД" if kind == "declared" else "СвОКВЭДотч"
        claim(
            "okved_primary_" + kind,
            code.get("КодОКВЭД"),
            code,
            "primary_activity_" + kind,
            tag + "/СвОКВЭДОсн",
        )
        if code.get("НаимОКВЭД"):
            claim(
                "okved_primary_" + kind + "_label",
                code["НаимОКВЭД"],
                code["НаимОКВЭД"],
                "activity_label",
                tag + "/СвОКВЭДОсн/@НаимОКВЭД",
            )
    claim("industry_match_basis", matches, codes, "selection_not_proof_of_production", "СвОКВЭД|СвОКВЭДотч")
    if len(codes) == 2 and codes["declared"].get("КодОКВЭД") != codes["reported"].get("КодОКВЭД"):
        claim(
            "primary_activity_disagreement",
            True,
            codes,
            "unresolved_declared_reported_difference",
            "СвОКВЭД|СвОКВЭДотч",
        )
    locality_value = {
        "attributes": dict(locality.attrib),
        "parts": [{"tag": e.tag, **e.attrib} for e in locality],
    }
    claim(
        "registered_locality",
        locality_value,
        ET.tostring(locality, encoding="unicode"),
        "registered_locality_not_production_address",
        "СведМН",
    )
    claim("msp_category", attrs["КатСубМСП"], attrs["КатСубМСП"], "registry_category_code", "@КатСубМСП")
    claim(
        "msp_subject_type", attrs["ВидСубМСП"], attrs["ВидСубМСП"], "registry_subject_type_code", "@ВидСубМСП"
    )
    claim(
        "msp_inclusion_date",
        iso(attrs["ДатаВклМСП"]),
        attrs["ДатаВклМСП"],
        "registry_inclusion_date",
        "@ДатаВклМСП",
    )
    if "ССЧР" in attrs:
        value = attrs["ССЧР"]
        if not value.isascii() or not value.isdigit():
            raise ValueError("Invalid annual headcount value")
        claim(
            "annual_average_headcount",
            int(value),
            value,
            "annual_average_headcount_of_legal_subject",
            "@ССЧР",
            period=str(int(release[:4]) - (2 if int(release[5:7]) <= 6 else 1)),
            unit="person",
            period_basis="FNS open-data passport, release-month rule; not occupational composition",
        )
    products = [dict(e.attrib) for e in document.findall("СвПрод")]
    if products:
        claim(
            "products_declared", products, products, "registry_product_declaration_not_site_output", "СвПрод"
        )
    raw_text = canonical(raw)
    return dict(
        source_id="SRC-005",
        source_key=key,
        content_sha256=hashlib.sha256(raw_text.encode()).hexdigest(),
        normalizer=VERSION,
        source_version=release,
        region_code="RU-ORE",
        entity_kind=entity_kind,
        role="registered_industry_subject",
        display_name=name,
        site_candidate=0,
        longitude=None,
        latitude=None,
        geometry_json="null",
        claims_json=canonical(claims),
        raw_json=raw_text,
        evidence_path=EXTRACT,
        evidence_line=line,
        originals=[],
        source_url=url,
        source_locator=locator,
        acquired_at=acquired_at,
        data_until=release,
        fact_period=release,
    )


def release_link(body):
    matches = {
        (datetime.strptime(match[1], "%d%m%Y").date(), match[0])
        for match in ARCHIVE.finditer(body.decode("utf-8-sig"))
    }
    check(matches, "В паспорте ФНС не найдена ссылка на открытый XML-архив.")
    date = max(date for date, _ in matches)
    urls = {url for published, url in matches if published == date}
    check(len(urls) == 1, "Паспорт ФНС указывает несколько архивов одного выпуска.")
    return date.isoformat(), urls.pop()


def selected_rows(archive_path, release, url, acquired_at, progress):
    records, evidence, keys = [], [], set()
    document_date = datetime.fromisoformat(release).strftime("%d.%m.%Y")
    with ZipFile(archive_path) as archive:
        members = archive.infolist()
        check(
            0 < len(members) <= 30000
            and len({m.filename for m in members}) == len(members)
            and sum(m.file_size for m in members) <= 32 * GIB,
            "Недопустимый размер или состав архива ФНС.",
        )
        progress.start("Отбор региона 56 и промышленных кодов", "files", len(members))
        size = 0
        for member in members:
            check(
                not member.is_dir()
                and re.fullmatch(r"[A-Za-z0-9_-]+\.xml", member.filename, re.I)
                and member.file_size <= 64 * 1024**2,
                "Недопустимый XML-член архива ФНС.",
            )
            with archive.open(member) as stream:
                events = ET.iterparse(stream, events=("start", "end"))
                _, root = next(events)
                check(
                    root.tag == "Файл"
                    and root.get("ТипИнф") == "РЕЕСТРМСП"
                    and root.get("ВерсФорм") == "4.06",
                    "Неподдерживаемый формат XML ФНС. Ожидается 4.06.",
                )
                attrs = dict(root.attrib)
                count = depth = 0
                sender_seen = False
                for event, node in events:
                    if event == "start":
                        depth += 1
                        if depth == 1:
                            if node.tag == "ИдОтпр":
                                check(
                                    not sender_seen and not count,
                                    "Неожиданный заголовок отправителя в XML ФНС.",
                                )
                                sender_seen = True
                            else:
                                check(node.tag == "Документ", "Неизвестный элемент в XML ФНС.")
                        if depth > 64:
                            raise PackageError("Слишком глубокий XML ФНС.")
                    elif depth == 1:
                        if node.tag == "ИдОтпр":
                            root.remove(node)
                            depth -= 1
                            continue
                        count += 1
                        locality = node.find("СведМН")
                        check(
                            node.get("ДатаСост") == document_date,
                            "Дата XML не соответствует объявленному выпуску ФНС.",
                        )
                        if (
                            locality is not None
                            and locality.get("КодРегион") == "56"
                            and any(industrial(code) for code in main_codes(node).values())
                        ):
                            raw = dict(
                                member=member.filename,
                                document_index=count,
                                file_attributes=attrs,
                                document_xml=ET.tostring(node, encoding="unicode"),
                            )
                            row = normalize_document(node, raw, len(records) + 1, acquired_at, release, url)
                            key = row["source_key"]
                            check(key not in keys, f"ФНС повторяет ключ {key}.")
                            encoded = (row["raw_json"] + "\n").encode()
                            size += len(encoded) + len(canonical(row).encode()) + 1
                            check(size <= MAX_RAW, "Отобранный XML превышает предел пакета приложения.")
                            keys.add(key)
                            records.append(row)
                            evidence.append(encoded)
                        root.remove(node)
                        depth -= 1
                    else:
                        depth -= 1
                check(
                    count == int(attrs["КолДок"]),
                    "Число XML-документов не совпадает с паспортом члена архива.",
                )
            progress.advance()
    progress.flush()
    check(records, "В завершённом архиве ФНС не найдено подходящих записей региона 56.")
    return records, b"".join(evidence)


def install_msp(store, job, report):
    stage = store.var / "runs" / job / "SRC-005"
    stage.mkdir(parents=True)
    progress = ImportProgress(stage / "progress.json", report)
    progress.start("Чтение паспорта открытых данных ФНС")
    release, url = release_link(small_response(PASSPORT, stage / "passport.html"))
    archive = stage / "official.zip"
    receipt = download(url, archive, progress, limit=8 * GIB, ranges=True)
    try:
        rows, evidence = selected_rows(archive, release, url, receipt["finished_at"], progress)
    except (BadZipFile, ET.ParseError, KeyError, ValueError, StopIteration) as error:
        if isinstance(error, PackageError):
            raise
        raise PackageError(f"Выгрузка ФНС не прошла проверку XML: {error}.") from error
    package = stage / "prepared.zip"
    write_slice(
        package,
        "SRC-005",
        rows,
        {EXTRACT: evidence},
        receipt["finished_at"],
        release=release,
        original=receipt,
    )
    return publish_install(store, "SRC-005", package, progress)
