"""Install the supported railway passport edition, keeping its original PDF."""

import subprocess
from shutil import which
from xml.etree.ElementTree import ParseError

from .package import PackageError, check
from .package_sources import publish_install, write_slice
from .progress import ImportProgress
from .roszheldor_parse import PDF_SHA, URL, extract, normalize
from .source_download import small_response
from .source_slices import EXTRACT, metadata
from .store import now


def install_roszheldor(store, job, report):
    stage = store.var / "runs" / job / "SRC-004"
    stage.mkdir(parents=True)
    progress = ImportProgress(stage / "progress.json", report)
    progress.start("Скачивание проверенного выпуска Росжелдора")
    original = stage / "passport.pdf"
    pdf = small_response(URL, original, limit=8 * 1024**2, redirects=False)
    acquired = now()
    digest = metadata(pdf)["sha256"]
    # shortcut: one reviewed PDF layout; validate table boundaries before supporting a new edition.
    check(
        pdf.startswith(b"%PDF-") and digest == PDF_SHA,
        "Росжелдор вернул другой выпуск PDF. Для него требуется проверка таблиц.",
    )
    command = which("pdftotext")
    check(command is not None, "Для разбора PDF Росжелдора требуется pdftotext (Poppler).")
    progress.start("Извлечение таблиц Росжелдора")
    bbox = stage / "tables.xhtml"
    try:
        subprocess.run(
            [command, "-bbox-layout", str(original), str(bbox)], check=True, capture_output=True, timeout=60
        )
        extracted = extract(bbox)
    except (subprocess.SubprocessError, ValueError, ParseError) as error:
        raise PackageError(f"Не удалось извлечь таблицы Росжелдора: {error}.") from error
    name = f"evidence/{digest}.pdf"
    rows = [normalize(row, index, acquired, name) for index, row in enumerate(extracted, 1)]
    for row in rows:
        row["originals"] = [name]
    evidence = {EXTRACT: "".join(row["raw_json"] + "\n" for row in rows).encode("utf-8"), name: pdf}
    package = stage / "prepared.zip"
    write_slice(package, "SRC-004", rows, evidence, acquired, original=dict(url=URL, **metadata(pdf)))
    return publish_install(store, "SRC-004", package, progress)
