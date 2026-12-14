"""Bounded transfers from the public publishers used by the installers."""
import hashlib
import re
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .package import PackageError, check
from .store import canonical, now

PUBLISHERS = {"download.geofabrik.de", "www.nalog.gov.ru", "file.nalog.ru", "productcenter.ru",
              "industrials.ru", "rlw.gov.ru"}
USER_AGENT = "NIROrenburgIndustry/0.1"
CHUNK = 1024 * 1024
RANGE = re.compile(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)")


def public_url(url):
    address = urlsplit(url)
    check(address.scheme == "https" and address.netloc in PUBLISHERS,
          "Переадресация ведёт за пределы публичного адреса источника.")
    return url


class PublisherRedirect(HTTPRedirectHandler):
    def __init__(self, allowed):
        self.allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check(self.allowed, f"{req.host}: источник перенаправил запрос.")
        return super().redirect_request(req, fp, code, msg, headers, public_url(newurl))


def open_publisher(url, headers=None, *, redirects=True):
    request = Request(public_url(url), headers={
        "User-Agent": USER_AGENT,
        "Accept-Encoding": "identity", **(headers or {}),
    })
    try:
        return build_opener(PublisherRedirect(redirects)).open(request, timeout=30)
    except HTTPError as error:
        raise PackageError(f"{request.host}: HTTP {error.code}.") from error
    except (OSError, URLError) as error:
        raise PackageError(f"{request.host}: не удалось получить открытые данные ({error.reason if isinstance(error, URLError) else error}).") from error


def small_response(url, destination, limit=2 * CHUNK, *, redirects=True):
    with open_publisher(url, redirects=redirects) as response:
        try:
            body = response.read(limit + 1)
        except (OSError, IncompleteRead) as error:
            raise PackageError(f"{urlsplit(url).hostname}: чтение ответа прервано ({error}).") from error
        check(response.status == 200 and len(body) <= limit, "Ответ источника отсутствует или слишком велик.")
        if destination is not None:
            destination.write_bytes(body)
    return body


def download(url, destination, progress, *, limit, ranges=False):
    """Keep the original file and receipt. Partial bytes remain under .part on failure."""
    partial = destination.with_suffix(destination.suffix + ".part")
    receipt = destination.with_suffix(destination.suffix + ".json")
    started = now()
    offset = 0
    total = None
    validator = None
    final_url = url
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    progress.start("Скачивание оригинала", "bytes")
    attempts = 0
    with partial.open("xb") as file:
        while total is None or offset < total:
            headers = {}
            if ranges:
                headers["Range"] = f"bytes={offset}-"
                if validator is not None:
                    headers["If-Range"] = validator
            with open_publisher(final_url, headers) as response:
                resolved = public_url(response.geturl())
                etag = response.headers.get("ETag")
                last_modified = response.headers.get("Last-Modified")
                current_validator = etag if etag and not etag.startswith("W/") else last_modified
                if response.status == 206:
                    match = RANGE.fullmatch(response.headers.get("Content-Range", ""))
                    check(ranges and match is not None, "Источник вернул несогласованный диапазон.")
                    first, last, expected = map(int, match.groups())
                    check(first == offset and first <= last < expected and (total is None or total == expected)
                          and (offset == 0 or resolved == final_url and current_validator == validator)
                          and (last + 1 == expected or current_validator is not None),
                          "Размер или версия исходного архива изменились во время скачивания.")
                    end = last + 1
                else:
                    check(response.status == 200 and offset == 0, "Источник не продолжил скачивание нужной версии.")
                    length = response.headers.get("Content-Length", "")
                    check(length.isdigit(), "Источник не указал размер исходного файла.")
                    end = expected = int(length)
                check(0 < expected <= limit, "Исходный файл превышает предел установщика.")
                total, validator, final_url = expected, current_validator, resolved
                start = offset
                while offset < end:
                    try:
                        chunk = response.read(min(CHUNK, end - offset))
                    except (OSError, IncompleteRead) as error:
                        if not ranges or validator is None:
                            raise PackageError(f"Скачивание прервано после {offset} байт.") from error
                        break
                    if not chunk:
                        break
                    file.write(chunk)
                    sha.update(chunk)
                    md5.update(chunk)
                    offset += len(chunk)
                    progress.advance(len(chunk))
                if offset < end:
                    if offset > start:
                        attempts = 0
                    attempts += 1
                    check(ranges and validator is not None and attempts <= 3,
                          f"Скачивание прервано после {offset} байт.")
                else:
                    attempts = 0
    progress.flush()
    partial.replace(destination)
    result = dict(url=url, final_url=final_url, bytes=offset, started_at=started, finished_at=now(),
                  validator=validator, sha256=sha.hexdigest(), md5=md5.hexdigest())
    receipt.write_text(canonical(result), encoding="utf-8")
    return result
