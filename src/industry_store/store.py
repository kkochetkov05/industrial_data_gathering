"""One project directory owns its database, import worker, logs and evidence."""
import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zipfile import BadZipFile
from zlib import error as ZlibError

from .package import PackageError
from .progress import ImportProgress
from .spatial import intersects


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Busy(Exception):
    pass


class Store:
    def __init__(self, project_dir):
        self.root = Path(project_dir).resolve(strict=True)
        self.var = self.root / "var"
        for name in ("runs", "logs", "tmp"):
            (self.var / name).mkdir(parents=True, exist_ok=True)
        resources = Path(__file__).parent
        with self.db() as db:
            db.executescript((resources / "schema.sql").read_text(encoding="utf-8"))
            cards = json.loads((resources / "catalog.json").read_text(encoding="utf-8"))
            db.executemany("INSERT OR IGNORE INTO sources VALUES (?, ?)",
                           [(r["catalog_id"], r["title"]) for r in cards])
        try:
            self._lock().close()
        except Busy:
            pass

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.var / "industry.sqlite")
        db.row_factory = sqlite3.Row
        db.create_function("fold", 1, str.casefold, deterministic=True)
        db.create_function("intersects", 5, intersects, deterministic=True)
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def _lock(self):
        # A separate SQLite write transaction is an OS-released, cross-process worker lock.
        lock = sqlite3.connect(self.var / "worker.sqlite", timeout=0, check_same_thread=False)
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            lock.close()
            if "locked" not in str(exc):
                raise
            raise Busy("Уже выполняется импорт.") from exc
        try:
            with self.db() as db:
                db.execute("UPDATE load_batches SET state='interrupted' WHERE state='running'")
                interrupted = db.execute("SELECT id FROM runs WHERE state='running'").fetchall()
                for run in interrupted:
                    snapshot = self._progress(run["id"])
                    self._log(run["id"], "Прервано", phase=snapshot.get("phase"))
                    db.execute("""UPDATE runs SET state='interrupted',finished=?,error=?,
                                  phase=coalesce(?,phase) WHERE id=?""",
                               (now(), "Процесс был остановлен до завершения.",
                                snapshot.get("phase"), run["id"]))
            return lock
        except BaseException:
            lock.close()
            raise

    def _log(self, run, event, **values):
        with (self.var / "logs" / f"{run}.jsonl").open("a", encoding="utf-8") as log:
            log.write(canonical(dict(time=now(), run=run, event=event, **values)) + "\n")

    def import_osm(self, path, *, kind="", role="", site_candidate=None, on_progress=None):
        """Import SRC-OSM/1 synchronously and return the run ID."""
        with Path(path).open("rb") as stream:
            return self.start_osm_import(stream, kind=kind, role=role, site_candidate=site_candidate, on_progress=on_progress)

    def start_osm_import(self, stream, *, kind="", role="", site_candidate=None, background=False, on_progress=None):
        """Take ownership of an SRC-OSM/1 stream before starting validation."""
        from .read_osm import MAX_OSM_BYTES

        if any(not isinstance(value, str) or len(value) > 500 for value in (kind, role)):
            raise ValueError("Недопустимый фильтр типа или роли.")
        if site_candidate is not None and type(site_candidate) is not bool:
            raise ValueError("Фильтр кандидатов должен быть true, false или None.")
        selection = dict(kind=kind, role=role, site_candidate=site_candidate)
        return self._start_import(stream, "SRC-OSM", selection, MAX_OSM_BYTES, background, on_progress=on_progress)

    def import_slice(self, source, path, *, kinds=(), categories=(), on_progress=None):
        with Path(path).open("rb") as stream:
            return self.start_slice_import(source, stream, kinds=kinds, categories=categories, on_progress=on_progress)

    def start_slice_import(self, source, stream, *, kinds=(), categories=(), background=False, on_progress=None):
        from .source_slices import FORMATS, MAX_ZIP

        if source not in FORMATS or set(kinds) - FORMATS[source][2].keys():
            raise ValueError("Недопустимый источник или тип субъекта.")
        if categories:
            from .trudvsem import INDUSTRY_CATEGORIES

            if source != "SRC-093" or set(categories) - INDUSTRY_CATEGORIES:
                raise ValueError("Недопустимый фильтр категорий.")
        selection = dict(kinds=sorted(set(kinds)), categories=sorted(set(categories)))
        return self._start_import(stream, source, selection, MAX_ZIP, background, on_progress=on_progress)

    def collect_trudvsem(self, *, categories=(), background=False, fetch=None, pause=None, on_progress=None):
        from .trudvsem import INDUSTRY_CATEGORIES

        if set(categories) - INDUSTRY_CATEGORIES:
            raise ValueError("Недопустимый фильтр категорий.")
        transport = {key: value for key, value in (("fetch", fetch), ("pause", pause)) if value is not None}
        return self._start_import(None, "SRC-093", dict(kinds=[], categories=sorted(set(categories)), mode="api"),
                                  0, background, transport=transport, on_progress=on_progress)

    def _start_import(self, stream, source, selection, max_bytes, background=False, *,
                      transport=None, on_progress=None, batch=False):
        lock = None if batch else self._lock()
        run = uuid.uuid4().hex
        raw = self.var / "runs" / run / "raw"
        try:
            raw.mkdir(parents=True)
            phase = "Получение страниц API" if stream is None else "Чтение пакета"
            with self.db() as db:
                db.execute("INSERT INTO runs(id,source,started,state,phase,selection) VALUES (?,?,?,'running',?,?)",
                           (run, source, now(), phase, canonical(selection)))
            self._log(run, phase, **selection)
            progress = ImportProgress(raw.parent / "progress.json", on_progress)
            if stream is not None:
                progress.start(phase, "bytes")
                with (raw / "package.zip").open("xb") as target:
                    total = 0
                    while chunk := stream.read(65536):
                        total += len(chunk)
                        if total > max_bytes:
                            raise PackageError(f"Пакет превышает {max_bytes // (1024 * 1024)} МиБ.")
                        target.write(chunk)
                        progress.advance(len(chunk))
            args = (run, source, selection, raw, lock, progress, transport)
            if background:
                threading.Thread(target=self._import, args=args, daemon=True).start()
            else:
                self._import(*args)
        except Exception as exc:
            try:
                self._fail(run, source, exc)
            finally:
                if lock is not None:
                    lock.close()
            if not isinstance(exc, PackageError):
                raise
        return run

    def _fail(self, run, source, exc):
        if isinstance(exc, PackageError):
            message = str(exc)
        elif isinstance(exc, (BadZipFile, KeyError, ValueError, TypeError, AttributeError,
                              RuntimeError, OverflowError, EOFError, ZlibError)):
            message = f"Некорректный архив или поля формата {source}/1."
        else:
            message = "Не удалось выполнить импорт. Проверьте место на диске и права записи."
        snapshot = self._progress(run)
        with self.db() as db:
            db.execute("""UPDATE runs SET state='failed',finished=?,error=?,phase=coalesce(?,phase)
                          WHERE id=? AND state='running'""",
                       (now(), message, snapshot.get("phase"), run))
        self._log(run, "Ошибка", cause=message, category=type(exc).__name__,
                  phase=snapshot.get("phase"), processed=snapshot.get("processed"), unit=snapshot.get("unit"))

    def _import(self, run, source, selection, raw, lock, progress, transport):
        try:
            is_osm = source == "SRC-OSM"
            regional = None
            if transport is None:
                progress.start("Проверка состава и хешей ZIP")
                self._log(run, progress.phase)
            if transport is not None:
                from .trudvsem import collect_pass

                observed, files, rows, total, regional = collect_pass(
                    raw, progress, lambda event, **values: self._log(run, event, **values), **transport)
            elif is_osm:
                from .read_osm import read_osm_package

                observed, files, rows, total = read_osm_package(raw / "package.zip", raw)
            else:
                from .source_slices import read_slice

                observed, files, rows, total = read_slice(raw / "package.zip", raw, source)
            phase = "Проверка строк и подготовка результата"
            progress.start(phase, "rows", total)
            with self.db() as db:
                db.execute("UPDATE runs SET phase=? WHERE id=?", (phase, run))
            self._log(run, phase, total=total, unit="rows")
            added = received = selected = 0
            with self.db() as db:
                for row in rows:
                    received += 1
                    progress.advance()
                    seen = observed
                    if is_osm and not matches_osm(row, selection):
                        continue
                    if not is_osm and not matches_slice(row, selection):
                        continue
                    key = row["source_key"]
                    file = row.pop("evidence_path")
                    evidence_line = row.pop("evidence_line", None)
                    originals = row.pop("originals", [])
                    if not is_osm:
                        from .source_slices import observed_at

                        seen = observed_at(row["acquired_at"])
                    locator = row["source_locator"]
                    signature = f"{row['normalizer']}\n{row['content_sha256']}"
                    geometry = json.loads(row.pop("geometry_json"))
                    payload = canonical(dict(
                        row, key=key, name=row["display_name"] or key, kind=row["entity_kind"],
                        geometry=geometry,
                    ))
                    selected += 1
                    digest = hashlib.sha256(signature.encode()).hexdigest()
                    insert = db.execute("INSERT OR IGNORE INTO versions(source,key,digest,payload) VALUES (?,?,?,?)",
                                        (source, key, digest, payload))
                    added += insert.rowcount
                    version = db.execute("SELECT id FROM versions WHERE source=? AND key=? AND digest=?",
                                         (source, key, digest)).fetchone()[0]
                    proof = (raw / file).relative_to(self.root).as_posix()
                    db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?)",
                               (run, version, seen, proof, locator, files[file]["sha256"]))
                    if evidence_line is not None:
                        db.execute("INSERT INTO observation_lines VALUES (?,?,?)", (run, version, evidence_line))
                    db.executemany("INSERT INTO observation_files VALUES (?,?,?,?)", [
                        (run, version, (raw / name).relative_to(self.root).as_posix(), files[name]["sha256"])
                        for name in originals
                    ])
                    db.execute("""INSERT INTO current_records VALUES (?,?,?,?,?)
                        ON CONFLICT(source,key) DO UPDATE SET version=excluded.version,run=excluded.run,
                        observed=excluded.observed WHERE excluded.observed>current_records.observed""",
                               (source, key, version, run, seen))
                progress.flush()
                received = regional if regional is not None else received
                db.execute("""UPDATE runs SET state='completed',finished=?,phase='Готово',
                              received=?,selected=?,added=? WHERE id=?""",
                           (now(), received, selected, added, run))
            self._log(run, "Готово", added=added, received=received, selected=selected)
        except Exception as exc:
            try:
                progress.flush()
            except OSError:
                pass
            self._fail(run, source, exc)
        finally:
            if lock is not None:
                lock.close()

    def runs(self):
        with self.db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM runs WHERE source GLOB 'SRC-*' ORDER BY started DESC")]

    def run(self, identifier):
        with self.db() as db:
            row = db.execute("SELECT * FROM runs WHERE id=? AND source GLOB 'SRC-*'", (identifier,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["progress"] = self._progress(identifier)
        if result["state"] == "running":
            result["phase"] = result["progress"].get("phase", result["phase"])
        if result["started"]:
            start = datetime.fromisoformat(result["started"])
            end = datetime.fromisoformat(result["finished"] or now())
            result["elapsed_seconds"] = max(0, (end - start).total_seconds())
        if result["source"] == "SRC-OSM":
            from .read_osm import MANIFEST, manifest_summary

            try:
                raw_manifest = (self.var / "runs" / identifier / MANIFEST).read_text(encoding="utf-8")
                result["package_manifest"] = manifest_summary(json.loads(raw_manifest))
            except (OSError, ValueError):
                result["package_manifest"] = None
        if result["source"] == "SRC-093":
            try:
                manifest = json.loads((self.var / "runs" / identifier / "manifest.json").read_text(encoding="utf-8"))
                result["regional_received"] = manifest["regional_received"]
                result["regional_unique"] = manifest["regional_unique"]
            except (OSError, ValueError, KeyError):
                pass
        return result

    def _progress(self, identifier):
        try:
            return json.loads((self.var / "runs" / identifier / "progress.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def sources(self):
        from .source_slices import FORMATS, LABELS

        with self.db() as db:
            cards = [dict(r) for r in db.execute("""SELECT s.*,count(c.key) AS records FROM sources s
                LEFT JOIN current_records c ON s.id=c.source WHERE s.id GLOB 'SRC-*' GROUP BY s.id ORDER BY s.id""")]
        for card in cards:
            source = card["id"]
            card["label"] = LABELS.get(source, card["title"])
            card["modes"] = ["import"] if source in LABELS else []
            card["filters"] = {"kind": FORMATS[source][2]} if source in FORMATS else {}
            if source == "SRC-093":
                from .trudvsem import INDUSTRY_CATEGORIES

                card["modes"].append("api")
                card["filters"]["categories"] = sorted(INDUSTRY_CATEGORIES)
            if source == "SRC-OSM":
                from .import_osm import KINDS

                card["filters"].update(kind=sorted(set(KINDS.values())), role=sorted(KINDS), site_candidate=True)
        return cards

    def records(self, run=None):
        scope, params = record_scope(run)
        with self.db() as db:
            rows = db.execute(f"SELECT r.version,r.run,v.payload {scope} ORDER BY v.source,v.key", params)
            return [dict(version=r["version"], run=r["run"], **json.loads(r["payload"])) for r in rows]

    def overview(self, run, page, page_size, filters=None):
        scope, params = record_scope(run, filters)
        with self.db() as db:
            db.execute("BEGIN")
            sources = [dict(row) for row in db.execute(f"""
                SELECT v.source, count(*) AS total,
                       count(json_extract(v.payload, '$.geometry.type')) AS mapped,
                       sum(coalesce(json_extract(v.payload, '$.site_candidate'), 0)) AS candidates
                {scope} GROUP BY v.source ORDER BY v.source
            """, params)]
            total = sum(source["total"] for source in sources)
            offset = (page - 1) * page_size
            rows = db.execute(f"""
                SELECT r.version, r.run, v.source, v.key,
                       json_extract(v.payload, '$.name') AS name,
                       json_extract(v.payload, '$.kind') AS kind
                {scope} ORDER BY v.source, v.key, r.version LIMIT ? OFFSET ?
            """, (*params, page_size, offset)).fetchall() if offset < total else []
            breakdown = [dict(row) for row in db.execute(f"""
                SELECT json_extract(v.payload, '$.kind') AS kind,
                       json_extract(v.payload, '$.role') AS role, count(*) AS total
                {scope} GROUP BY kind, role ORDER BY total DESC, kind, role
            """, params)]
            indicators = record_indicators(db, scope, params)
            return sources, rows, breakdown, indicators

    def record_types(self):
        scope, params = record_scope(None)
        with self.db() as db:
            return [(row["kind"], row["role"]) for row in db.execute(f"""
                SELECT DISTINCT json_extract(v.payload, '$.kind') kind,
                                json_extract(v.payload, '$.role') role {scope}
            """, params)]

    def analytics(self, source):
        with self.db() as db:
            db.execute("BEGIN")
            return self.analytics_detail(db, analytics_totals(db), source)

    def analytics_detail(self, db, totals, source):
        if source is None and totals:
            source = totals[0]["source"]
        if source is None:
            return totals, None
        card = db.execute("SELECT title FROM sources WHERE id=? AND id GLOB 'SRC-*'", (source,)).fetchone()
        if card is None:
            raise KeyError(source)
        detail = dict(source=source, title=card["title"], total=0, mapped=0, groups=[], indicators={})
        summary = next((row for row in totals if row["source"] == source), None)
        if summary is None:
            return totals, detail
        detail.update(summary)
        scope, params = record_scope(None, {"source": [source]})
        if source in ("SRC-001", "SRC-002", "SRC-093"):
            city = source != "SRC-093"
            groups = {}
            for row in db.execute(f"""
                SELECT v.key, r.version, r.run, json_extract(v.payload, '$.claims_json') AS claims
                {scope} ORDER BY v.key
            """, params):
                label = claim_group(json.loads(row["claims"] or "[]"), city=city)
                group = groups.setdefault(label, dict(
                    label=label[1], named=label[0] == "named", total=0,
                    example=dict(key=row["key"], version=row["version"], run=row["run"]),
                ))
                group["total"] += 1
            detail["groups"] = list(groups.values())
        else:
            detail["groups"] = [dict(row) for row in db.execute(f"""
                SELECT CASE WHEN trim(json_extract(v.payload, '$.kind')) <> ''
                            THEN json_extract(v.payload, '$.kind') END AS kind, count(*) AS total
                {scope} GROUP BY kind
            """, params)]
        if source in ("SRC-OSM", "SRC-005"):
            detail["indicators"] = record_indicators(db, scope, params)
        if source == "SRC-OSM":
            candidates, values = record_scope(None, {"candidate": True})
            detail["indicators"]["candidates"] = db.execute(
                f"SELECT count(*) {candidates}", values).fetchone()[0]
        return totals, detail

    def map_points(self, run, filters=None):
        scope, params = record_scope(run, filters)
        with self.db() as db:
            rows = db.execute(f"""
                SELECT version, run, longitude, latitude FROM (
                    SELECT r.version, r.run,
                           json_extract(v.payload, CASE
                               WHEN v.source='SRC-OSM' THEN '$.longitude'
                               WHEN json_extract(v.payload, '$.geometry.type')='Polygon'
                                   THEN '$.geometry.coordinates[0][0][0]'
                               ELSE '$.geometry.coordinates[0]' END) AS longitude,
                           json_extract(v.payload, CASE
                               WHEN v.source='SRC-OSM' THEN '$.latitude'
                               WHEN json_extract(v.payload, '$.geometry.type')='Polygon'
                                   THEN '$.geometry.coordinates[0][0][1]'
                               ELSE '$.geometry.coordinates[1]' END) AS latitude
                    {scope}
                ) WHERE longitude IS NOT NULL AND latitude IS NOT NULL
            """, params)
            return [tuple(row) for row in rows]

    def map_shapes(self, run, filters):
        scope, params = record_scope(run, filters)
        with self.db() as db:
            return [
                dict(version=row["version"], run=row["run"], geometry=json.loads(row["geometry"]))
                for row in db.execute(f"""
                    SELECT r.version,r.run,json_extract(v.payload,'$.geometry') AS geometry
                    {scope} AND json_extract(v.payload,'$.geometry.type') IN ('Polygon','MultiPolygon')
                """, params)
            ]

    def map_geometry(self, version, run):
        with self.db() as db:
            row = db.execute("""
                SELECT v.source, json_extract(v.payload, '$.name') AS name,
                       json_extract(v.payload, '$.geometry') AS geometry
                FROM observations o JOIN versions v ON v.id=o.version
                WHERE o.version=? AND o.run=? AND v.source GLOB 'SRC-*'
            """, (version, run)).fetchone()
            if row and row["geometry"]:
                return {"source": row["source"], "name": row["name"], "geometry": json.loads(row["geometry"])}

    def detail(self, version, run):
        with self.db() as db:
            row = db.execute("""SELECT o.*,v.payload,v.source,l.line AS evidence_line FROM observations o
                JOIN versions v ON v.id=o.version LEFT JOIN observation_lines l ON l.run=o.run AND l.version=o.version
                WHERE o.version=? AND o.run=? AND v.source GLOB 'SRC-*'""", (version, run)).fetchone()
            if row:
                result = dict(row)
                if result["evidence_line"] is None:
                    del result["evidence_line"]
                result["originals"] = [dict(file) for file in db.execute(
                    "SELECT path,hash FROM observation_files WHERE run=? AND version=? ORDER BY path", (run, version))]
                payload = json.loads(row["payload"])
                other = db.execute("""SELECT 1 FROM observations o JOIN versions v ON v.id=o.version
                    WHERE v.source=? AND v.key=? AND o.observed=? AND o.version<>? LIMIT 1""",
                    (row["source"], payload["key"], row["observed"], version)).fetchone()
                return result | {"payload": payload, "ambiguous": bool(other)}

    def evidence_line(self, version, run):
        """Return the exact bytes of an OSM observation's source line, if present."""
        detail = self.detail(version, run)
        if detail is None or "evidence_line" not in detail:
            return None
        path = (self.root / detail["evidence"]).resolve()
        if not path.is_relative_to(self.var.resolve()):
            raise ValueError("Файл доказательства находится за пределами проекта.")
        with path.open("rb") as proof:
            for number, line in enumerate(proof, 1):
                if number == detail["evidence_line"]:
                    return line
        raise ValueError("Строка доказательства отсутствует.")


def matches_osm(row, selection):
    return (
        (not selection["kind"] or row["entity_kind"] == selection["kind"])
        and (not selection["role"] or row["role"] == selection["role"])
        and (selection["site_candidate"] is None or row["site_candidate"] == selection["site_candidate"])
    )


def analytics_totals(db):
    scope, params = record_scope(None)
    return [dict(row) for row in db.execute(f"""
        SELECT v.source, count(*) AS total,
               count(json_extract(v.payload, '$.geometry.type')) AS mapped
        {scope} GROUP BY v.source ORDER BY total DESC, v.source
    """, params)]


def claim_group(claims, *, city):
    property_name = "catalog_city_label" if city else "vacancy_category_context"
    labels = set()
    for claim in claims:
        if claim.get("property") != property_name:
            continue
        value = claim.get("value")
        if not city:
            value = value.get("specialisation") if isinstance(value, dict) else None
        values = value if isinstance(value, list) else [value]
        labels.update(label.strip() for label in values if isinstance(label, str) and label.strip())
    if len(labels) > 1:
        return ("multiple", "Несколько меток")
    if labels:
        return ("named", labels.pop())
    return ("missing", "Не указано")


def record_indicators(db, scope, params):
    return dict(db.execute(f"""
        SELECT count(CASE WHEN v.source='SRC-093' THEN 1 END) AS vacancies,
               count(CASE WHEN v.source='SRC-005' AND EXISTS (
                  SELECT 1 FROM json_each(json_extract(v.payload,'$.claims_json'))
                  WHERE json_extract(value,'$.property')='annual_average_headcount'
               ) THEN 1 END) AS headcount,
               count(CASE WHEN v.source='SRC-005' AND EXISTS (
                  SELECT 1 FROM json_each(json_extract(v.payload,'$.claims_json'))
                  WHERE json_extract(value,'$.property')='products_declared'
               ) THEN 1 END) AS declarations,
               count(CASE WHEN v.source='SRC-OSM' AND
                 json_extract(json_extract(v.payload,'$.raw_json'),'$.tags.product') IS NOT NULL
                 THEN 1 END) AS osm_product
        {scope}
    """, params).fetchone())


def record_scope(run, filters=None):
    if run is None:
        table, clauses, params = "current_records", [], []
    else:
        table, clauses, params = "observations", ["r.run=?"], [run]
    clauses.append("v.source GLOB 'SRC-*'")
    filters = filters or {}
    for key, field in (("source", "v.source"), ("kind", "json_extract(v.payload, '$.kind')"),
                       ("role", "json_extract(v.payload, '$.role')")):
        values = filters.get(key, [])
        if values:
            clauses.append(f"{field} IN ({','.join('?' for _ in values)})")
            params.extend(values)
    if filters.get("geometry"):
        terms = {"yes": "IS NOT NULL", "no": "IS NULL"}
        clauses.append("(" + " OR ".join("json_extract(v.payload, '$.geometry.type') " + terms[v]
                                         for v in filters["geometry"]) + ")")
    if filters.get("candidate"):
        clauses.append("v.source='SRC-OSM' AND json_extract(v.payload, '$.site_candidate')=1")
    if query := filters.get("q"):
        clauses.append("(instr(fold(v.key), ?) > 0 OR instr(fold(json_extract(v.payload, '$.name')), ?) > 0)")
        params.extend([query.casefold()] * 2)
    if bounds := filters.get("bounds"):
        clauses.append("intersects(json_extract(v.payload, '$.geometry'), ?, ?, ?, ?)")
        params.extend(bounds)
    return f"FROM {table} r JOIN versions v ON v.id=r.version WHERE " + " AND ".join(clauses), params


def matches_slice(row, selection):
    if selection["kinds"] and row["entity_kind"] not in selection["kinds"]:
        return False
    if selection["categories"]:
        vacancy = json.loads(row["raw_json"])
        return (vacancy.get("category") or {}).get("specialisation") in selection["categories"]
    return True
