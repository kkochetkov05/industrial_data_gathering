"""Bounded regional GET pass and the historical labour-demand normalizer."""
import http.client
import json
import socket
from time import monotonic, sleep

from .package import PackageError, check
from .source_slices import MANIFEST, RECORDS, metadata, observed_at
from .store import canonical, now

HOST = "opendata.trudvsem.ru"
ROUTE = "/api/v1/vacancies/region/5600000000000"
BASE = f"https://{HOST}{ROUTE}"
REGION = "5600000000000"
INDUSTRY_CATEGORIES = {
    "Производство", "Металлургия, металлообработка", "Пищевая промышленность",
    "Химическая, нефтехимическая, топливная промышленность", "Добывающая промышленность",
    "Электроэнергетика", "Машиностроение", "Легкая промышленность",
    "Лесная, деревообрабатывающая, целлюлозно-бумажная промышленность",
}
LAST_PAGE = 100
MAX_RESPONSE = 5_000_000


def page_url(page):
    return f"{BASE}?offset={page}&limit=100"


def page_name(page):
    return f"evidence/page-{page:03}.json"


def page_items(data):
    check(isinstance(data, dict) and str(data.get("status")) == "200", "Ошибка прикладного ответа API.")
    results = data["results"]
    items = [] if results == {} else results["vacancies"]
    check(isinstance(items, list) and len(items) <= 100, "Некорректная форма страницы API.")
    for item in items:
        vacancy = item["vacancy"]
        check(isinstance(vacancy.get("id"), str) and vacancy["id"].strip()
              and vacancy.get("region", {}).get("region_code") == REGION,
              "Пропущен ID вакансии или запись относится к другому региону.")
    return items


def decode_page(body):
    try:
        data = json.loads(body)
        items = page_items(data)
        value = data["meta"]["total"]
        check(type(value) is int or (isinstance(value, str) and value.isascii() and value.isdigit()),
              "Некорректный счётчик издателя API.")
        total = int(value)
        check(0 <= total <= 10000, "Региональный объём выходит за предел 10 000 вакансий.")
        return items, total
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        if isinstance(exc, PackageError):
            raise
        raise PackageError("Некорректная страница API.") from exc


def category(vacancy):
    return (vacancy.get("category") or {}).get("specialisation")


def normalize(vacancy, receipt, position):
    path = page_name(receipt["page"])
    locator = f"$.results.vacancies[{position}].vacancy"
    proof = dict(artifact=path, sha256=receipt["sha256"], json_locator=locator)
    properties = {
        "vacancy_title_context": vacancy.get("job-name"),
        "vacancy_employer_context": vacancy.get("company"),
        "vacancy_category_context": vacancy.get("category"),
        "vacancy_duties_context": vacancy.get("duty"),
        "vacancy_requirements_context": vacancy.get("requirement"),
        "vacancy_workplaces_context": vacancy.get("work_places"),
        "vacancy_address_context": vacancy.get("addresses"),
        "vacancy_salary_context": {k: vacancy.get(k) for k in ("salary", "salary_min", "salary_max", "currency")},
        "vacancy_dates_context": {k: vacancy.get(k) for k in ("creation-date", "date_modify")},
    }
    claims = [dict(property=k, value=v, raw_value=v, semantic_type="published_labour_demand",
                   unit=None, fact_period=None, evidence=proof) for k, v in properties.items()]
    raw = canonical(vacancy)
    return dict(source_id="SRC-093", source_key=vacancy["id"], entity_kind="job_posting",
                content_sha256=metadata(raw.encode())["sha256"], normalizer="common-trudvsem-1",
                source_version=receipt["sha256"], region_code="RU-ORE", role="industrial_category_vacancy",
                display_name=vacancy.get("job-name"), site_candidate=0, longitude=None, latitude=None,
                geometry_json="null", claims_json=canonical(claims), raw_json=raw,
                evidence_path=path, originals=[], source_url=receipt["url"], source_locator=locator,
                acquired_at=receipt["completed_at"], data_until=None, fact_period=None)


def append_page(body, receipt, selected, seen):
    items, publisher_total = decode_page(body)
    receipt.update(count=len(items), publisher_total=publisher_total)
    for position, item in enumerate(items):
        vacancy = item["vacancy"]
        seen.add(vacancy["id"])
        if category(vacancy) in INDUSTRY_CATEGORIES:
            row = normalize(vacancy, receipt, position)
            old = selected.get(vacancy["id"])
            if old is None or observed_at(row["acquired_at"]) > observed_at(old["acquired_at"]):
                selected[vacancy["id"]] = row


def totals(pages, seen):
    return dict(regional_received=sum(p["count"] for p in pages), regional_unique=len(seen))


def check_regional_total(pages, seen):
    publisher_totals = {page["publisher_total"] for page in pages}
    if len(publisher_totals) == 1:
        expected = next(iter(publisher_totals))
        check(len(seen) == expected, "Число уникальных вакансий расходится со счётчиком API "
              f"(ожидалось {expected}, получено {len(seen)}).")


def validate_saved_pass(raw, files, manifest):
    pages = manifest["pages"]
    check(isinstance(pages, list) and 1 <= len(pages) <= LAST_PAGE + 1 and
          {p for p in files if p.startswith("evidence/")} == {page_name(i) for i in range(len(pages))},
          "В пакете не хватает последовательных страниц API.")
    selected, seen = {}, set()
    for i, receipt in enumerate(pages):
        name = page_name(i)
        check(receipt["page"] == i and receipt["url"] == page_url(i)
              and receipt["sha256"] == files[name]["sha256"] and files[name]["bytes"] <= MAX_RESPONSE
              and observed_at(receipt["completed_at"]) <= observed_at(manifest["acquired_at"]),
              "Паспорт страницы не соответствует сохранённому ответу.")
        expected = receipt.copy()
        append_page((raw / name).read_bytes(), expected, selected, seen)
        check(receipt == expected and bool(receipt["count"]) == (i < len(pages) - 1),
              "Проход API должен закончиться первой пустой страницей.")
    check_regional_total(pages, seen)
    check(all(manifest[key] == value for key, value in totals(pages, seen).items()),
          "Региональные счётчики не совпадают с ответами.")
    return selected


def validate_vacancy(row, proof, expected):
    check(row == expected.get(proof.get("id")), "Вакансия не соответствует исходной странице API.")


def historical_pass(root, stage):
    receipts, evidence, selected, seen = [], {}, {}, set()
    with (stage / "page-index.jsonl").open(encoding="utf-8") as index:
        for i, line in enumerate(index):
            entry = json.loads(line)
            path = (root / entry["path"]).resolve(strict=True)
            check(path.is_relative_to(stage) and entry["page"] == i and i <= LAST_PAGE
                  and entry["url"] == page_url(i) and entry["http_status"] == "200"
                  and entry["exit_code"] == 0 and (not receipts or receipts[-1]["count"]),
                  "Недопустимый исторический индекс прохода.")
            body = path.read_bytes()
            info = metadata(body)
            check(len(body) <= MAX_RESPONSE and all(entry[key] == value for key, value in info.items()),
                  "Изменён исторический ответ API.")
            receipt = {key: entry[key] for key in ("page", "url", "completed_at", "count", "publisher_total", "sha256")}
            expected = receipt.copy()
            append_page(body, receipt, selected, seen)
            check(receipt == expected, "Индекс не соответствует ответу API.")
            receipts.append(receipt)
            evidence[page_name(i)] = body
    check(receipts and receipts[-1]["count"] == 0, "Исторический проход не завершён.")
    check_regional_total(receipts, seen)
    with (stage / "selected-records.jsonl").open(encoding="utf-8") as stream:
        old = {r["source_key"]: r["content_sha256"] for r in map(json.loads, stream)}
    check(old == {key: row["content_sha256"] for key, row in selected.items()},
          "Сохранённый промышленный отбор не совпадает с повторным разбором страниц.")
    return list(selected.values()), evidence, receipts, totals(receipts, seen)


def fetch_page(page):
    connection = http.client.HTTPSConnection(HOST, timeout=12)
    try:
        connection.connect()
        sock = connection.sock
        deadline = monotonic() + 45
        sock.settimeout(45)
        connection.request("GET", f"{ROUTE}?offset={page}&limit=100",
                           headers={"User-Agent": "NIRSourceResearch/0.1"})
        response = connection.getresponse()
        body = bytearray()
        while len(body) <= MAX_RESPONSE and not response.isclosed():
            left = deadline - monotonic()
            if left <= 0:
                raise TimeoutError("API response deadline")
            sock.settimeout(left)
            chunk = response.read1(min(65536, MAX_RESPONSE + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
        if len(body) <= MAX_RESPONSE and response.length:
            raise http.client.IncompleteRead(bytes(body), response.length)
        return response.status, bytes(body)
    finally:
        connection.close()


def collect_pass(raw, progress, log, *, fetch=fetch_page, pause=sleep, retry_transport=False):
    from .package_sources import jsonl_bytes

    pages, files, selected, seen = [], {}, {}, set()
    (raw / "evidence").mkdir()
    progress.start("Получение страниц API", "pages")
    log(progress.phase)
    index = raw.parent / "page-index.jsonl"
    with index.open("x", encoding="utf-8") as receipts:
        for page in range(LAST_PAGE + 1):
            receipt = dict(page=page, url=page_url(page), request_started_at=now())
            for attempt in range(1, 3):
                try:
                    status, body = fetch(page)
                    break
                except (OSError, http.client.HTTPException) as exc:
                    cause = "имя API не разрешилось (DNS)" if isinstance(exc, socket.gaierror) else (
                        "истёк тайм-аут" if isinstance(exc, TimeoutError) else type(exc).__name__)
                    failure = dict(receipt, completed_at=now(), cause=cause)
                    log("Сбой запроса API", phase=progress.phase, attempt=attempt, **failure)
                    if retry_transport and attempt == 1 and isinstance(
                            exc, (TimeoutError, ConnectionError, http.client.IncompleteRead)):
                        pause(5)
                        receipt["request_started_at"] = now()
                        continue
                    receipts.write(canonical(failure) + "\n")
                    receipts.flush()
                    raise PackageError(f"Страница {page}: {cause}. Сохранено страниц: {len(pages)}.") from exc
            name = page_name(page)
            (raw / name).write_bytes(body)
            info = metadata(body)
            files[name] = info
            receipt.update(completed_at=now(), http_status=status, **info)
            try:
                check(status == 200, f"Страница {page}: HTTP {status}. Сохранено ответов: {len(pages) + 1}.")
                check(len(body) <= MAX_RESPONSE, f"Страница {page} превышает 5 МБ.")
                append_page(body, receipt, selected, seen)
            finally:
                receipts.write(canonical(receipt) + "\n")
                receipts.flush()
                log("Ответ API", phase=progress.phase, **receipt)
            pages.append(receipt)
            progress.advance()
            if receipt["count"] == 0:
                break
            if page < LAST_PAGE:
                pause(2)
        else:
            raise PackageError("Достигнут предел страниц API без завершающей пустой страницы.")
    check_regional_total(pages, seen)
    rows = list(selected.values())
    body = jsonl_bytes(rows)
    (raw / RECORDS).write_bytes(body)
    files[RECORDS] = metadata(body)
    counts = totals(pages, seen)
    manifest = dict(format=1, source="SRC-093", acquired_at=pages[-1]["completed_at"],
                    record_count=len(rows), files=files, pages=pages, **counts)
    (raw.parent / MANIFEST).write_text(canonical(manifest), encoding="utf-8")
    return observed_at(manifest["acquired_at"]), files, rows, len(rows), counts["regional_received"]
