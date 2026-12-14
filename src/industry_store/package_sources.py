"""Package explicitly supplied historical normalization outputs without network access."""
import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from .package import check
from .source_slices import EXTRACT, FORMATS, MANIFEST, RECORDS, metadata, observed_at
from .store import canonical


def jsonl_bytes(rows):
    return "".join(canonical(row) + "\n" for row in rows).encode()


def write_slice(path, source, rows, evidence, acquired, **extra):
    files = {RECORDS: jsonl_bytes(rows), **evidence}
    manifest = dict(format=1, source=source, acquired_at=acquired, record_count=len(rows),
                    files={name: metadata(body) for name, body in files.items()}, **extra)
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, "x", ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
        archive.writestr(MANIFEST, canonical(manifest))


def validate_package(package, source, scratch):
    """Use the same archive and row checks as the importer, without publishing to SQLite."""
    from tempfile import TemporaryDirectory
    from .read_osm import MAX_OSM_BYTES, read_osm_package
    from .source_slices import MAX_ZIP, read_slice

    osm = source == "SRC-OSM"
    check(package.stat().st_size <= (MAX_OSM_BYTES if osm else MAX_ZIP),
          "Подготовленный пакет превышает предел импорта.")
    with TemporaryDirectory(prefix="verify-", dir=scratch) as folder:
        raw = Path(folder) / "raw"
        raw.mkdir()
        _, _, rows, _ = read_osm_package(package, raw) if osm else read_slice(package, raw, source)
        for _ in rows:
            pass
        return json.loads((raw.parent / MANIFEST).read_text(encoding="utf-8"))


def publish_install(store, source, package, progress):
    """Replace the old package only after the normal importer validates every row."""
    target = store.var / "packages"
    target.mkdir(exist_ok=True)
    check(target.resolve() == target, "Каталог пакетов должен находиться внутри приложения.")
    progress.start("Проверка подготовленного пакета")
    manifest = validate_package(package, source, package.parent)
    package.replace(target / f"{source}.zip")
    return manifest["record_count"]


def historical_package(root, stage, source, output):
    rows = [json.loads(line) for line in (stage / "selected-records.jsonl").open(encoding="utf-8")]
    check(rows and all(row["source_id"] == source for row in rows), "Чужой или пустой срез.")
    if source == "SRC-093":
        from .trudvsem import historical_pass

        rows, evidence, receipts, totals = historical_pass(root, stage)
        write_slice(output, source, rows, evidence, receipts[-1]["completed_at"], pages=receipts, **totals)
        return
    line_numbers = {r["evidence_line"] for r in rows}
    extracted = []
    remap = {}
    source_paths = {r["evidence_path"] for r in rows}
    check(len(source_paths) == 1, "Ожидается единый файл исторического извлечения.")

    def inside(relative):
        path = (root / relative).resolve(strict=True)
        check(path.is_relative_to(stage), "Доказательство находится за пределами входного среза.")
        return path

    with inside(source_paths.pop()).open("rb") as stream:
        for number, line in enumerate(stream, 1):
            if number in line_numbers:
                extracted.append(line)
                remap[number] = len(extracted)
    evidence = {EXTRACT: b"".join(extracted)}
    for row in rows:
        originals = set()
        for claim in json.loads(row["claims_json"]):
            refs = claim.get("evidence")
            for ref in refs if isinstance(refs, list) else [refs]:
                if not isinstance(ref, dict):
                    continue
                path = inside(ref.get("path") or ref["artifact"])
                extension = "pdf" if source == "SRC-004" else "html"
                name = f"evidence/{ref['sha256']}.{extension}"
                if name not in evidence:
                    body = path.read_bytes()
                    check(metadata(body)["sha256"] == ref["sha256"], "Исторический оригинал изменён.")
                    evidence[name] = body
                originals.add(name)
        row.update(evidence_path=EXTRACT, evidence_line=remap[row["evidence_line"]], originals=sorted(originals))
    acquired = max(rows, key=lambda row: observed_at(row["acquired_at"]))["acquired_at"]
    write_slice(output, source, rows, evidence, acquired)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=FORMATS)
    parser.add_argument("--research-root", type=Path, required=True)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    historical_package(args.research_root.resolve(strict=True), args.stage.resolve(strict=True), args.source, args.output)


if __name__ == "__main__":
    main()
