"""Persist source selections while a single local worker installs or imports them."""
import json
import logging
from threading import Thread
from uuid import uuid4

from .msp_install import install_msp
from .osm_install import install_osm
from .package import PackageError, check
from .package_sources import publish_install, write_slice
from .productcenter_install import install_productcenter
from .progress import ImportProgress
from .read_osm import MAX_OSM_BYTES
from .source_slices import MAX_RAW, MAX_ZIP
from .store import canonical, now
from .trudvsem import collect_pass, page_name


def package_path(store, source):
    path = store.var / "packages" / f"{source}.zip"
    return path if path.is_file() and path.resolve() == path else None


def install_vacancies(store, job, report):
    log = store.var / "logs" / f"{job}-SRC-093.jsonl"
    stage = store.var / "runs" / job / "SRC-093"
    raw = stage / "raw"
    raw.mkdir(parents=True)
    acquired, _, rows, _, _ = collect_pass(
        raw, ImportProgress(stage / "progress.json", report), lambda event, **data: log_event(log, event, **data),
        retry_transport=True,
    )
    manifest = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
    pages = manifest["pages"]
    check(sum(file["bytes"] for file in manifest["files"].values()) <= MAX_RAW,
          "Исходные ответы превышают предел распакованного пакета.")
    evidence = {page_name(i): (raw / page_name(i)).read_bytes() for i in range(len(pages))}
    package = stage / "prepared.zip"
    write_slice(package, "SRC-093", rows, evidence, acquired, pages=pages,
                regional_received=manifest["regional_received"], regional_unique=manifest["regional_unique"])
    return publish_install(store, "SRC-093", package, ImportProgress(stage / "progress.json", report))


INSTALLERS = {"SRC-OSM": install_osm, "SRC-005": install_msp, "SRC-093": install_vacancies,
              "SRC-002": install_productcenter}
MANUAL_INSTALL_REASONS = {
    "SRC-001": "Только из ZIP. Региональный список возвращает HTTP 403.",
    "SRC-004": "Только из ZIP. Сертификат сайта не проходит проверку.",
}


def log_event(path, event, **data):
    with path.open("a", encoding="utf-8") as file:
        file.write(canonical(dict(event=event, **data)) + "\n")


def batch_status(store, identifier=None):
    with store.db() as db:
        if identifier is None:
            row = db.execute("SELECT * FROM load_batches ORDER BY started DESC LIMIT 1").fetchone()
        else:
            row = db.execute("SELECT * FROM load_batches WHERE id=?", (identifier,)).fetchone()
    return dict(row) | {"items": json.loads(row["items"])} if row else None


def start_batch(store, action, sources):
    lock = store._lock()
    identifier = uuid4().hex
    items = [dict(source=source, state="pending") for source in sources]
    try:
        with store.db() as db:
            db.execute("INSERT INTO load_batches VALUES (?,?,?,'running',?)",
                       (identifier, action, now(), canonical(items)))
        Thread(target=run_batch, args=(store, identifier, action, items, lock), daemon=True).start()
    except BaseException:
        lock.close()
        raise
    return identifier


def run_batch(store, identifier, action, items, lock):
    def save(state="running"):
        with store.db() as db:
            db.execute("UPDATE load_batches SET state=?,items=? WHERE id=?", (state, canonical(items), identifier))

    try:
        for item in items:
            source = item["source"]
            item["state"] = "running"
            save()

            def report(progress):
                item["phase"] = progress["phase"]
                item["processed"] = progress["processed"]
                item["unit"] = progress["unit"]
                item["total"] = progress["total"]
                save()

            try:
                if action == "install":
                    installer = INSTALLERS.get(source)
                    check(installer is not None,
                          MANUAL_INSTALL_REASONS.get(source, "Автоматическая установка пока недоступна."))
                    item["count"] = installer(store, identifier, report)
                else:
                    path = package_path(store, source)
                    check(path is not None, "Локальный пакет не найден.")
                    osm = source == "SRC-OSM"
                    selection = dict(kind="", role="", site_candidate=None) if osm else dict(kinds=[], categories=[])
                    with path.open("rb") as stream:
                        run_id = store._start_import(stream, source, selection, MAX_OSM_BYTES if osm else MAX_ZIP,
                                                     batch=True)
                    item["run"] = run_id
                    run = store.run(run_id)
                    check(run["state"] == "completed", run["error"] or "Импорт не завершён.")
                    item["count"] = run["selected"]
                item["state"] = "completed"
            except PackageError as error:
                item.update(state="failed", error=str(error))
            except Exception:
                item.update(state="failed", error="Не удалось обработать источник. Проверьте доступ и место на диске.")
                logging.getLogger(__name__).exception("Сбой операции %s для %s", identifier, source)
            save()
        failed = sum(item["state"] == "failed" for item in items)
        save("failed" if failed == len(items) else "partial" if failed else "completed")
    finally:
        lock.close()
