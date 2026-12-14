"""Install the regional scope reachable through linked clean Industrials routes."""

from time import sleep
from urllib.robotparser import RobotFileParser

from .industrials_parse import BASE, LIST, detail, listing, normalize
from .package import PackageError, check
from .package_sources import publish_install, write_slice
from .progress import ImportProgress
from .source_download import USER_AGENT, small_response
from .source_slices import EXTRACT, MAX_RAW, metadata
from .store import now


def install_industrials(store, job, report):
    stage = store.var / "runs" / job / "SRC-001"
    stage.mkdir(parents=True)
    progress = ImportProgress(stage / "progress.json", report)
    progress.start("Чтение правил доступа Industrials")
    try:
        policy = small_response(BASE + "/robots.txt", stage / "robots.txt", redirects=False)
        lines = policy.decode("utf-8-sig").splitlines()
        check(
            any(line.lower().startswith("user-agent:") for line in lines),
            "Industrials не вернул правила robots.txt.",
        )
        robots = RobotFileParser()
        robots.parse(lines)
        return collect_catalogue(store, stage, progress, robots)
    except PackageError:
        raise
    except (ValueError, KeyError) as error:
        raise PackageError(f"Формат Industrials изменился: {error}.") from error


def collect_catalogue(store, stage, progress, robots):
    rate = robots.request_rate(USER_AGENT)
    pause = max(5, robots.crawl_delay(USER_AGENT) or 0, rate.seconds / rate.requests if rate else 0)
    evidence = {}
    evidence_bytes = 0

    def fetch(url):
        nonlocal evidence_bytes
        check(robots.can_fetch(USER_AGENT, url), f"Правила Industrials запрещают получение {url}.")
        sleep(pause)
        stamp = now()
        body = small_response(url, None, redirects=False)
        info = metadata(body)
        name = f"evidence/{info['sha256']}.html"
        if name not in evidence:
            evidence_bytes += len(body)
            check(evidence_bytes <= MAX_RAW, "Исходные страницы Industrials превышают предел пакета.")
        evidence[name] = body
        return body.decode("utf-8-sig"), dict(url=url, path=name, retrieved_at=stamp, **info)

    progress.start("Получение регионального списка Industrials")
    html, response = fetch(LIST)
    root = listing(html, LIST)
    branches = [url for url in root["linked_branches"] if url != LIST]
    check(len(branches) < 40, "Пагинация Industrials превысила ожидаемый диапазон.")
    listings = [response]
    references, excluded = {}, set()

    def include(parsed, response):
        excluded.update(parsed["excluded_pagination"])
        for card in parsed["cards"]:
            references.setdefault(card["url"], []).append(dict(listing=card, response=response))

    include(root, response)
    progress.start("Получение связанных разделов Industrials", "pages", len(branches))
    for url in branches:
        html, response = fetch(url)
        include(listing(html, url), response)
        listings.append(response)
        progress.advance()

    regional = [
        (url, entries)
        for url, entries in references.items()
        if any("оренбургск" in (entry["listing"]["locality_label"] or "").lower() for entry in entries)
    ]
    check(0 < len(regional) <= 500, "Число региональных карточек Industrials вне ожидаемого диапазона.")
    rows = []
    progress.start("Получение карточек Industrials", "rows", len(regional))
    for url, occurrences in regional:
        html, response = fetch(url)
        raw = dict(
            url=url, listing_occurrences=occurrences, detail=detail(html, url), detail_response=response
        )
        row = normalize(raw, len(rows) + 1)
        row["originals"] = sorted({response["path"], *(item["response"]["path"] for item in occurrences)})
        rows.append(row)
        progress.advance()
    evidence[EXTRACT] = "".join(row["raw_json"] + "\n" for row in rows).encode("utf-8")
    package = stage / "prepared.zip"
    write_slice(
        package,
        "SRC-001",
        rows,
        evidence,
        now(),
        listings=listings,
        publisher_declared_count=root["publisher_declared_count"],
        excluded_query_pages=sorted(excluded),
    )
    return publish_install(store, "SRC-001", package, progress)
