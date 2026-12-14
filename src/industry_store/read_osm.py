"""Verify an SRC-OSM/1 archive and read its paired JSONL lines."""
import hashlib
import json
from datetime import datetime, timezone
from zipfile import ZipFile

from .import_osm import normalize
from .package import PackageError, check
from .package_osm import EVIDENCE, RECORDS
from .store import canonical

MAX_ARCHIVE_MIB = 32
MAX_OSM_BYTES = MAX_ARCHIVE_MIB * 1024 * 1024
MAX_UNPACKED_MIB = 128
MAX_LINE_BYTES = 4 * 1024 * 1024
MANIFEST = "manifest.json"


def manifest_data(archive):
    check(archive.getinfo(MANIFEST).file_size <= 65536, "Слишком большой манифест SRC-OSM/1.")
    return archive.read(MANIFEST)


def manifest_summary(manifest):
    if isinstance(manifest, dict) and manifest.get("source") == "SRC-OSM" and manifest.get("format") == 1:
        date = manifest.get("acquired_at")
        count = manifest.get("record_count")
        if isinstance(date, str) and len(date) <= 40 and type(count) is int and 0 < count <= MAX_UNPACKED_MIB * 1024 * 1024:
            return {"date": date, "count": count}
    return None


def read_osm_package(path, raw):
    with ZipFile(path) as archive:
        members = archive.infolist()
        names = {MANIFEST, RECORDS, EVIDENCE}
        check(len(members) == len(names) and set(archive.namelist()) == names,
              "Неверный состав файлов SRC-OSM/1.")
        for member in members:
            check(member.orig_filename == member.filename and (member.external_attr >> 28) in (0, 8),
                  "Недопустимый путь или тип файла в SRC-OSM/1.")
        check(sum(m.file_size for m in members) <= MAX_UNPACKED_MIB * 1024 * 1024,
              f"Распакованный пакет SRC-OSM/1 превышает {MAX_UNPACKED_MIB} МиБ.")
        manifest_bytes = manifest_data(archive)
        manifest = json.loads(manifest_bytes.decode("utf-8"))
        check(isinstance(manifest, dict) and type(manifest.get("format")) is int
              and manifest["format"] == 1 and manifest.get("source") == "SRC-OSM"
              and manifest.get("normalizer") == "portable-osm-1", "Требуется пакет SRC-OSM/1.")
        date = manifest.get("acquired_at")
        check(isinstance(date, str), "Не указана дата получения SRC-OSM/1.")
        try:
            moment = datetime.fromisoformat(date.replace("Z", "+00:00"))
            check(moment.tzinfo is not None, "Для даты получения нужен часовой пояс.")
            observed = moment.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (ValueError, OverflowError) as exc:
            raise PackageError("Недопустимая дата получения SRC-OSM/1. Требуется ISO 8601 с часовым поясом.") from exc
        count = manifest.get("record_count")
        check(type(count) is int and count > 0, "Недопустимое число записей SRC-OSM/1.")
        files = manifest.get("files")
        check(isinstance(files, dict) and set(files) == names - {MANIFEST},
              "Состав пакета SRC-OSM/1 отличается от манифеста.")
        for name, metadata in files.items():
            check(isinstance(metadata, dict) and type(metadata.get("bytes")) is int
                  and count <= metadata["bytes"] == archive.getinfo(name).file_size,
                  f"Размер файла {name} отличается от манифеста или числа записей.")
            dest = raw / name
            dest.parent.mkdir(exist_ok=True)
            digest = hashlib.sha256()
            size = 0
            with archive.open(name) as source, dest.open("xb") as target:
                while chunk := source.read(65536):
                    size += len(chunk)
                    digest.update(chunk)
                    target.write(chunk)
            check(size == metadata["bytes"] and digest.hexdigest() == metadata.get("sha256"),
                  f"Размер или SHA-256 файла {name} отличается от манифеста.")
        (raw.parent / MANIFEST).write_bytes(manifest_bytes)
    return observed, files, osm_rows(raw, count, date), count


def osm_rows(raw, count, date):
    keys = set()
    with (raw / RECORDS).open("rb") as records, (raw / EVIDENCE).open("rb") as evidence:
        for line in range(1, count + 1):
            try:
                record_bytes = records.readline(MAX_LINE_BYTES + 1)
                evidence_bytes = evidence.readline(MAX_LINE_BYTES + 1)
                check(record_bytes and evidence_bytes, "Строк меньше, чем указано в манифесте.")
                check(max(len(record_bytes), len(evidence_bytes)) <= MAX_LINE_BYTES,
                      "Строка JSONL превышает 4 МиБ.")
                record = json.loads(record_bytes.decode("utf-8"))
                expected = normalize(json.loads(evidence_bytes.decode("utf-8")), line)
                expected["evidence_path"] = EVIDENCE
                check(expected["acquired_at"] == date, "Дата получения отличается от манифеста.")
                check(canonical(record) == canonical(expected),
                      "Нормализованная запись отличается от исходной строки.")
                key = expected["source_key"]
                check(key not in keys, f"Повторный ключ OSM {key}.")
            except (ValueError, RecursionError) as exc:
                raise PackageError(f"Строка {line}: {exc}") from exc
            keys.add(key)
            yield expected
        check(not records.read(1) and not evidence.read(1),
              f"Строка {count + 1}: строк больше, чем указано в манифесте.")
