import json
import math
import secrets
from functools import lru_cache
from urllib.parse import urlencode
from zipfile import BadZipFile
from zlib import error as ZlibError

from flask import Flask, abort, jsonify, render_template, request, send_file, url_for

from industry_store import Busy, Store
from industry_store.acquisition import INSTALLERS, MANUAL_INSTALL_REASONS, batch_status, package_path, start_batch
from industry_store.package_sources import validate_package
from industry_store.store import canonical
from industry_store.dashboards import (
    BANDS, BASIS, DASHBOARDS, OSM_LAYERS, QUESTIONS, dashboard_page, rubles,
)
from industry_store.import_osm import KINDS
from industry_store.read_osm import MAX_OSM_BYTES
from industry_store.source_slices import FORMATS, LABELS as SOURCE_LABELS, MAX_ZIP
from industry_store.trudvsem import INDUSTRY_CATEGORIES

PAGE_SIZE = 50
UNITS = {source: spec[1] for source, spec in FORMATS.items()} | {"SRC-OSM": "Элемент OSM"}
KIND_LABELS = {kind: name for spec in FORMATS.values() for kind, name in spec[2].items()} | {
    "catalog_entry": "Карточка каталога", "job_posting": "Вакансия",
    "building": "Здание", "industrial_zone": "Промзона", "site_candidate": "Кандидат площадки",
    "installation": "Установка", "installation_candidate": "Кандидат вспомогательной установки",
    "infrastructure_candidate": "Кандидат инфраструктуры", "production_unit_candidate": "Кандидат производственного узла",
    "service_candidate": "Кандидат сервисного объекта", "storage_candidate": "Кандидат объекта хранения",
    "unresolved_object": "Объект с неуточнённой ролью",
}


def percentage(count, total):
    if not total:
        return "—"
    share = 100 * count / total
    if 0 < share < 0.1:
        return "<0,1%"
    return f"{share:.1f}%".replace(".", ",")


def create_app(project_dir):
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=MAX_ZIP, TRUSTED_HOSTS=["127.0.0.1", "localhost"])
    store = Store(project_dir)
    token = secrets.token_urlsafe(32)

    @app.template_filter("zip_labels")
    def zip_labels(values, labels=None):
        labels = labels or {}
        return [(value, labels.get(value, value)) for value in values]

    def local_path(source):
        return package_path(store, source)

    def file_stamp(path):
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    @lru_cache(maxsize=12)
    def package_manifest(source, path, _stamp):
        try:
            return validate_package(path, source, store.var / "tmp")
        except (OSError, ValueError, BadZipFile, KeyError, RuntimeError, ZlibError,
                AttributeError, TypeError, EOFError, OverflowError, SyntaxError):
            return None

    def local_info(source):
        path = local_path(source)
        if path is None:
            return None
        try:
            stamp = file_stamp(path)
            manifest = package_manifest(source, path, stamp)
            if stamp != file_stamp(path):
                return None
        except OSError:
            return None
        summary = None if manifest is None else {
            "date": manifest["acquired_at"], "count": manifest["record_count"],
        }
        return {"bytes": stamp[2], "manifest": summary}, canonical(manifest) if summary else None

    def imported_package(source, signature, runs):
        if not signature:
            return None
        for run in runs:
            if run["source"] != source or run["state"] != "completed":
                continue
            try:
                selection = json.loads(run["selection"])
            except ValueError:
                continue
            if not isinstance(selection, dict):
                continue
            if selection.get("mode") == "api" or any(
                selection.get(key) not in (None, "", []) for key in ("kind", "role", "site_candidate", "kinds", "categories")
            ):
                continue
            manifest = store.var / "runs" / run["id"] / "manifest.json"
            try:
                if canonical(json.loads(manifest.read_text(encoding="utf-8"))) == signature:
                    return run["id"]
            except (OSError, ValueError):
                continue
        return None

    def catalog():
        sources = store.sources()
        latest = {}
        runs = store.runs()
        for run in runs:
            if run["state"] == "completed":
                latest.setdefault(run["source"], run)
        for card in sources:
            identifier = card["id"]
            modes = ["local", "file"] if identifier in UNITS else []
            if identifier == "SRC-093":
                modes.append("api")
            last = latest.get(identifier)
            info, signature = (local_info(identifier) or (None, None)) if modes else (None, None)
            card.update(label=SOURCE_LABELS.get(identifier, card["title"]),
                        modes=modes, unit=UNITS.get(identifier),
                        local=info, can_install=identifier in INSTALLERS,
                        install_reason=MANUAL_INSTALL_REASONS.get(identifier),
                        imported_run=imported_package(identifier, signature, runs),
                        last={"count": last["selected"], "date": last["finished"]} if last else None,
                        filters={"kind": FORMATS[identifier][2]} if identifier in FORMATS else {})
            if identifier == "SRC-093":
                card["filters"].update(categories=sorted(INDUSTRY_CATEGORIES), region="Оренбургская область")
            if identifier == "SRC-OSM":
                card["filters"].update(kind=sorted(set(KINDS.values())), role=sorted(KINDS), site_candidate=True)
        return sources

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    def selected_run():
        run = request.args.get("run") or None
        if run and not store.run(run):
            abort(404)
        return run

    def filters():
        result = {key: request.args.getlist(key) for key in ("source", "kind", "role", "geometry")}
        if any(len(values) > 40 or any(len(value) > 200 for value in values) for values in result.values()):
            abort(400)
        result = {key: list(filter(None, values)) for key, values in result.items()}
        if set(result["geometry"]) - {"yes", "no"}:
            abort(400)
        result["q"] = request.args.get("q", "").strip()[:200]
        result["candidate"] = request.args.get("candidate") == "1"
        extent = request.args.get("bounds")
        if extent:
            try:
                west, south, east, north = map(float, extent.split(","))
                if not all(map(math.isfinite, (west, south, east, north))) or west >= east or south >= north:
                    abort(400)
                result["bounds"] = west, south, east, north
            except ValueError:
                abort(400)
        return result

    @app.get("/")
    def overview():
        run = selected_run()
        page = request.args.get("page", 1, type=int)
        if page < 1:
            abort(404)
        selected = filters()
        sources, rows, breakdown, indicators = store.overview(run, page, PAGE_SIZE, selected)
        total = sum(source["total"] for source in sources)
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if page > pages:
            abort(404)
        available = store.record_types()
        totals = {item["source"]: item["total"] for item in sources}
        base = [(k, v) for k, v in request.args.items(multi=True) if k != "page"]
        map_query = urlencode([(k, v) for k, v in base if k != "bounds"])
        return render_template(
            "overview.html", rows=rows, run=run, sources=sources,
            source_labels=SOURCE_LABELS, total=total,
            mapped=sum(item["mapped"] for item in sources), totals=totals,
            candidates=sum(item["candidates"] for item in sources), indicators=indicators,
            kinds=sorted({kind for kind, _ in available}), kind_labels=KIND_LABELS,
            roles=sorted({role for _, role in available if role}),
            breakdown=breakdown, selected=selected, map_query=map_query,
            page=page, pages=pages, first=(page - 1) * PAGE_SIZE + 1,
            page_url=lambda n: "/?" + urlencode([*base, ("page", n)]),
        )

    @app.get("/analytics")
    def analytics():
        source = request.args.get("source")
        requested = request.args.get("view")
        options = dict(request.args)
        if (requested not in (None, "data", "sources", *DASHBOARDS)
                or options.get("question") not in (None, *QUESTIONS)
                or options.get("layer") not in (None, *OSM_LAYERS)):
            abort(404)
        options["page"] = request.args.get("page", 1, type=int)
        options["element"] = request.args.get("element", type=int)
        try:
            view, sources, selected, dashboard = dashboard_page(store, source, requested, options)
        except KeyError as error:
            if source is None or error.args != (source,):
                raise
            abort(404)
        for row in sources:
            row["label"] = SOURCE_LABELS.get(row["source"], row["source"])
        if selected:
            source = selected["source"]
            selected["label"] = SOURCE_LABELS.get(source, selected["title"])
            groups = selected["groups"]
            for group in groups:
                if "kind" in group:
                    kind = group["kind"]
                    group["label"] = KIND_LABELS.get(kind, kind) if kind else "Не указано"
            groups.sort(key=lambda group: (-group["total"], group["label"]))
            if source in ("SRC-001", "SRC-002"):
                named = [group for group in groups if group["named"]]
                other = named[8:]
                if other:
                    groups = named[:8] + [group for group in groups if not group["named"]]
                    example = min((group["example"] for group in other), key=lambda record: record["key"])
                    groups.append(dict(label="Другие города", total=sum(group["total"] for group in other),
                                       children=other, example=example))
                    groups.sort(key=lambda group: (-group["total"], group["label"]))
            selected["groups"] = groups

        def listing_url(page):
            fields = {
                "vacancies": ("category", "category_kind"),
                "msp": ("industry", "period", "band"),
                "osm": ("layer", "cell"),
            }[view]
            return url_for("analytics", view=view, page=page, _anchor="drilldown",
                           **{key: options[key] for key in fields if key in options})

        return render_template(
            "analytics.html", sources=sources, selected=selected, units=UNITS,
            total=sum(row["total"] for row in sources), mapped=sum(row["mapped"] for row in sources),
            percentage=percentage, view=view, dashboards=DASHBOARDS, dashboard=dashboard, options=options,
            source_labels=SOURCE_LABELS, questions=QUESTIONS, layers=OSM_LAYERS, bands=BANDS, basis_labels=BASIS,
            rubles=rubles, listing_url=listing_url,
        )

    @app.get("/load")
    def load():
        runs = store.runs()
        active = next((r["id"] for r in runs if r["state"] == "running"), None)
        initial = request.args.get("run") or active or (runs[0]["id"] if runs else None)
        source = request.args.get("source")
        if initial and not store.run(initial):
            abort(404)
        return render_template(
            "load.html", runs=runs, sources=catalog(), token=token, initial=initial, active=active,
            batch=batch_status(store), initial_source=source,
        )

    @app.get("/api/load-batches")
    def latest_batch():
        active = next((r["id"] for r in store.runs() if r["state"] == "running"), None)
        return jsonify(batch=batch_status(store), active=active)

    @app.post("/api/load-batches")
    def launch_batch():
        if request.headers.get("X-Import-Token") != token:
            abort(403)
        payload = request.get_json(silent=True)
        action = payload.get("action") if isinstance(payload, dict) else None
        chosen = payload.get("sources") if isinstance(payload, dict) else None
        if (action not in ("install", "import") or not isinstance(chosen, list)
                or not 1 <= len(chosen) <= len(UNITS)
                or any(not isinstance(source, str) or source not in UNITS for source in chosen)
                or len(set(chosen)) != len(chosen)):
            return jsonify(error="Отметьте источники для установки или импорта."), 400
        try:
            identifier = start_batch(store, action, chosen)
        except Busy:
            return jsonify(error="Уже выполняется установка или импорт."), 409
        return jsonify(id=identifier), 202

    @app.get("/api/sources")
    def sources():
        return jsonify(catalog())

    @app.get("/api/runs")
    def runs():
        return jsonify(store.runs())

    @app.post("/api/runs")
    def start():
        if request.headers.get("X-Import-Token") != token:
            abort(403)
        source = request.args.get("source")
        mode = request.args.get("mode")
        kind = request.args.get("kind", "")
        role = request.args.get("role", "")
        candidate = request.args.get("site_candidate", "")
        osm = source == "SRC-OSM"
        valid_modes = {"local", "file"} if source in UNITS else set()
        if source == "SRC-093":
            valid_modes.add("api")
        allowed = {"source", "mode", "kind", "role", "site_candidate", "category"}
        categories = request.args.getlist("category")
        kinds = request.args.getlist("kind")
        if (mode not in valid_modes or len(kind) > 500 or len(role) > 500
                or candidate not in ("", "true", "false") or (not osm and (role or candidate))
                or (source != "SRC-093" and categories) or set(request.args) - allowed
                or len(categories) > 9 or len(kinds) > 10):
            return jsonify(error="Проверьте режим и фильтр."), 400
        limit = MAX_OSM_BYTES if osm else MAX_ZIP
        request.max_content_length = limit
        if request.content_length is not None and request.content_length > limit:
            abort(413)
        try:
            if mode == "api":
                identifier = store.collect_trudvsem(categories=categories, background=True)
            else:
                def start_stream(stream):
                    if osm:
                        return store.start_osm_import(stream, kind=kind, role=role, background=True,
                                                      site_candidate={"": None, "true": True, "false": False}[candidate])
                    return store.start_slice_import(source, stream, kinds=[k for k in kinds if k],
                                                    categories=categories, background=True)

                if mode == "file":
                    identifier = start_stream(request.stream)
                else:
                    path = local_path(source)
                    if path is None:
                        return jsonify(error=f"Локальный {source}.zip не найден в var/packages."), 404
                    with path.open("rb") as stream:
                        identifier = start_stream(stream)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Busy:
            active = next((r["id"] for r in store.runs() if r["state"] == "running"), None)
            return jsonify(error="Уже выполняется импорт.", id=active), 409
        except FileNotFoundError:
            return jsonify(error="Пакет исчез. Обновите страницу или выберите ZIP с компьютера."), 404
        return jsonify(id=identifier), 202

    @app.get("/api/runs/<identifier>")
    def state(identifier):
        return jsonify(store.run(identifier) or abort(404))

    @app.get("/api/runs/<identifier>/log")
    def log(identifier):
        if not store.run(identifier):
            abort(404)
        return send_file(store.var / "logs" / f"{identifier}.jsonl", mimetype="text/plain")

    @app.get("/api/records")
    def records():
        run = selected_run()
        if not request.args.keys() - {"run"}:
            return jsonify(store.records(run))
        page = max(1, request.args.get("page", 1, type=int))
        sources, rows, _, _ = store.overview(run, page, PAGE_SIZE, filters())
        return jsonify(records=[dict(row) for row in rows], total=sum(source["total"] for source in sources))

    @app.get("/api/map")
    def map_points():
        return jsonify(store.map_points(selected_run(), filters()))

    @app.get("/api/map/shapes")
    def map_shapes():
        selected = filters()
        if "bounds" not in selected:
            abort(400)
        return jsonify(store.map_shapes(selected_run(), selected))

    @app.get("/api/map/<int:version>")
    def map_geometry(version):
        geometry = store.map_geometry(version, request.args.get("run", ""))
        return jsonify(geometry or abort(404))

    @app.get("/record/<int:version>")
    def detail(version):
        record = store.detail(version, request.args.get("run", "")) or abort(404)
        tags = json.loads(record["payload"]["raw_json"])["tags"] if record["source"] == "SRC-OSM" else {}
        payload = record["payload"]
        claims = json.loads(payload.get("claims_json", "[]"))
        return render_template("detail.html", record=record, tags=tags, claims=claims,
                               source_label=SOURCE_LABELS[record["source"]],
                               kind_label=KIND_LABELS.get(payload["kind"], payload["kind"]))

    @app.get("/api/versions/<int:version>")
    def version_info(version):
        record = store.detail(version, request.args.get("run", "")) or abort(404)
        return jsonify(record)

    @app.get("/evidence/<int:version>")
    def evidence(version):
        record = store.detail(version, request.args.get("run", "")) or abort(404)
        path = (store.root / record["evidence"]).resolve()
        if not path.is_relative_to(store.var.resolve()) or not path.is_file():
            abort(404)
        if "evidence_line" in record:
            try:
                line = store.evidence_line(version, record["run"])
            except (OSError, ValueError):
                abort(404)
            if line is None:
                abort(404)
            return app.response_class(line, mimetype="text/plain")
        if record["source"] == "SRC-093":
            import re

            locator = re.fullmatch(r"\$\.results\.vacancies\[(\d+)\]\.vacancy", record["locator"])
            if locator is None:
                abort(404)
            try:
                vacancy = json.loads(path.read_bytes())["results"]["vacancies"][int(locator[1])]["vacancy"]
            except (OSError, ValueError, IndexError, KeyError, TypeError):
                abort(404)
            return app.response_class(json.dumps(vacancy, ensure_ascii=False, indent=2), mimetype="text/plain")
        return send_file(path, mimetype="text/plain")

    @app.get("/api/artifacts/<int:version>/<int:index>")
    def artifact(version, index):
        record = store.detail(version, request.args.get("run", "")) or abort(404)
        files = record["originals"]
        if record["source"] == "SRC-093" and index == 0:
            files = [{"path": record["evidence"]}]
        if index >= len(files):
            abort(404)
        path = (store.root / files[index]["path"]).resolve()
        if not path.is_relative_to(store.var.resolve()) or not path.is_file():
            abort(404)
        return send_file(path, as_attachment=True)

    return app
