"""Install all cards discovered in the publisher's linked regional listings."""

import re
from time import sleep
from urllib.robotparser import RobotFileParser

from .package import PackageError, check
from .package_sources import publish_install, write_slice
from .productcenter_parse import BASE, LIST, detail, listing, normalize
from .progress import ImportProgress
from .source_download import USER_AGENT, small_response
from .source_slices import EXTRACT, MAX_RAW, metadata
from .store import now


def install_productcenter(store, job, report):
    stage = store.var / "runs" / job / "SRC-002"
    stage.mkdir(parents=True)
    progress = ImportProgress(stage / "progress.json", report)
    progress.start("Чтение правил доступа ProductCenter")
    policy = small_response(BASE + "/robots.txt", stage / "robots.txt", redirects=False)
    check(b"User-agent:" in policy, "ProductCenter не вернул правила robots.txt.")
    robots = RobotFileParser()
    robots.parse(policy.decode("utf-8-sig").splitlines())
    rate = robots.request_rate(USER_AGENT)
    pause = max(2, robots.crawl_delay(USER_AGENT) or 0, rate.seconds / rate.requests if rate else 0)
    evidence = {}
    evidence_bytes = 0

    def fetch(url):
        nonlocal evidence_bytes
        check(robots.can_fetch(USER_AGENT, url), f"Правила ProductCenter запрещают получение {url}.")
        sleep(pause)
        stamp = now()
        body = small_response(url, None, redirects=False)
        info = metadata(body)
        name = f"evidence/{info['sha256']}.html"
        if name not in evidence:
            evidence_bytes += len(body)
            check(evidence_bytes <= MAX_RAW, "Исходные страницы ProductCenter превышают предел пакета.")
        evidence[name] = body
        return body.decode("utf-8-sig"), dict(url=url, path=name, retrieved_at=stamp, **info)

    references, listings, queue = {}, [], [LIST]
    declared = set()
    progress.start("Получение страниц списка ProductCenter", "pages")
    try:
        while queue:
            url = queue.pop(0)
            if any(page["url"] == url for page in listings):
                continue
            check(len(listings) < 10, "Пагинация ProductCenter превысила ожидаемый диапазон.")
            html, response = fetch(url)
            parsed = listing(html, url)
            listings.append(response)
            if parsed["publisher_declared_count"] is not None:
                declared.add(parsed["publisher_declared_count"])
            for card in parsed["cards"]:
                references.setdefault(card["producer_id"], []).append(
                    dict(listing=card, listing_response=response)
                )
            queue.extend(parsed["pages"])
            progress.advance()
        check(0 < len(references) <= 500, "Число карточек ProductCenter вне ожидаемого диапазона.")
        rows = []
        progress.start("Получение карточек ProductCenter", "rows", len(references))
        for producer, occurrences in references.items():
            first = occurrences[0]
            card_url = first["listing"]["url"]
            check(
                re.fullmatch(r"https://productcenter\.ru/producers/" + producer + r"/[^?#]+", card_url),
                "Некорректный адрес карточки ProductCenter.",
            )
            html, response = fetch(card_url)
            raw = dict(
                **first,
                listing_occurrences=occurrences,
                collection_client_date=response["retrieved_at"][:10],
                detail=detail(html, producer),
                detail_status="parsed",
                detail_response=response,
            )
            row = normalize(raw, len(rows) + 1, html)
            row["originals"] = sorted(
                {response["path"], *(item["listing_response"]["path"] for item in occurrences)}
            )
            rows.append(row)
            progress.advance()
    except (UnicodeError, ValueError) as error:
        if isinstance(error, PackageError):
            raise
        raise PackageError(f"Формат ProductCenter изменился: {error}.") from error
    evidence[EXTRACT] = "".join(row["raw_json"] + "\n" for row in rows).encode("utf-8")
    package = stage / "prepared.zip"
    write_slice(
        package,
        "SRC-002",
        rows,
        evidence,
        now(),
        publisher_declared_counts=sorted(declared),
        listings=listings,
    )
    return publish_install(store, "SRC-002", package, progress)
