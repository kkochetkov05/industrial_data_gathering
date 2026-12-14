"""Build a portable SRC-OSM package from a qualified JSONL file."""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from .import_osm import normalize
from .store import canonical

RECORDS = "records.jsonl"
EVIDENCE = "evidence/objects-qualified.jsonl"


def build_package(input_path, project_dir):
    packages = project_dir / "var" / "packages"
    destination = packages / "SRC-OSM.zip"
    if input_path.resolve() == destination.resolve():
        raise ValueError("Пути исходного файла и пакета совпадают")
    packages.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="osm-package-", dir=packages.parent) as temp:
        work = Path(temp)
        records_file = work / RECORDS
        evidence_file = work / "objects-qualified.jsonl"
        records_hash, evidence_hash = hashlib.sha256(), hashlib.sha256()
        keys = set()
        acquired_at = None
        with (
            input_path.open("rb") as source,
            records_file.open("wb") as records,
            evidence_file.open("wb") as evidence,
        ):
            for line, raw in enumerate(source, 1):
                try:
                    record = normalize(json.loads(raw.decode("utf-8")), line)
                    key = record["source_key"]
                    if key in keys:
                        raise ValueError(f"Повторный ключ OSM {key}")
                    if acquired_at is None:
                        acquired_at = record["acquired_at"]
                        if datetime.fromisoformat(acquired_at.replace("Z", "+00:00")).tzinfo is None:
                            raise ValueError("Для даты получения нужен часовой пояс")
                    if record["acquired_at"] != acquired_at:
                        raise ValueError("Дата получения отличается от первой строки")
                    record["evidence_path"] = EVIDENCE
                    encoded = (canonical(record) + "\n").encode("utf-8")
                except (ValueError, RecursionError) as exc:
                    raise ValueError(f"Строка {line}: {exc}") from exc
                keys.add(key)
                records.write(encoded)
                evidence.write(raw)
                records_hash.update(encoded)
                evidence_hash.update(raw)
        if not keys:
            raise ValueError("Входной JSONL не содержит записей")

        manifest = {
            "format": 1,
            "source": "SRC-OSM",
            "normalizer": record["normalizer"],
            "acquired_at": acquired_at,
            "record_count": len(keys),
            "files": {
                RECORDS: {"bytes": records_file.stat().st_size, "sha256": records_hash.hexdigest()},
                EVIDENCE: {"bytes": evidence_file.stat().st_size, "sha256": evidence_hash.hexdigest()},
            },
        }
        staged = work / destination.name
        with ZipFile(staged, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", canonical(manifest) + "\n")
            archive.write(records_file, RECORDS)
            archive.write(evidence_file, EVIDENCE)
        packages.mkdir(exist_ok=True)
        staged.replace(destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description="Собрать локальный ZIP источника SRC-OSM")
    parser.add_argument("--project-dir", required=True, type=Path)
    parser.add_argument("input", type=Path, help="Сохранённый квалифицированный JSONL")
    args = parser.parse_args()
    try:
        print(build_package(args.input, args.project_dir))
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Ошибка сборки SRC-OSM: {exc}\n")


if __name__ == "__main__":
    main()
