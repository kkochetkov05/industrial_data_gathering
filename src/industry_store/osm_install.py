"""Install an OSM slice from a downloaded Geofabrik PBF, with local geometry selection."""

import json
import re
from collections import Counter

import osmium
from shapely.geometry import Point, mapping, shape

from .package import check
from .package_osm import build_package
from .package_sources import publish_install
from .progress import ImportProgress
from .source_download import download, small_response
from .source_slices import observed_at
from .store import canonical

DUMP = "https://download.geofabrik.de/russia/volga-fed-district/volga-fed-district-latest.osm.pbf"
GROUP_ROLES = {
    "production_candidate": "production_object_scale_unresolved",
    "energy_site": "energy_site_candidate",
    "extraction_site": "extraction_site_candidate",
    "water_waste_site": "water_site_candidate",
    "energy_installation": "energy_installation_context",
    "extraction_installation": "extraction_installation_context",
    "industrial_building": "industrial_building_context",
    "industrial_land": "industrial_territory_context",
    "industrial_unspecified": "industrial_scope_unresolved",
}

# Initial tag rules from the research extractor, prior to the historical manual role review.
PREFIXES = [
    "disused",
    "abandoned",
    "demolished",
    "razed",
    "construction",
    "proposed",
    "ruins",
    "removed",
    "was",
]
TAG_GROUPS = {
    "man_made": {
        "works": "production_candidate",
        "water_works": "water_waste_site",
        "wastewater_plant": "water_waste_site",
        "petroleum_well": "extraction_installation",
        "gas_well": "extraction_installation",
        "mineshaft": "extraction_installation",
        "adit": "extraction_installation",
    },
    "landuse": {"industrial": "industrial_land", "quarry": "extraction_site"},
    "building": {"industrial": "industrial_building", "manufacture": "industrial_building"},
    "power": {"plant": "energy_site", "generator": "energy_installation"},
    "industrial": {},
}
KEYS = {key: (None, key) for key in TAG_GROUPS}
KEYS.update({f"{prefix}:{key}": (prefix, key) for prefix in PREFIXES for key in TAG_GROUPS})
INDUSTRY = {
    "factory",
    "works",
    "manufacturing",
    "food",
    "bakery",
    "brewery",
    "dairy",
    "slaughterhouse",
    "sawmill",
    "furniture",
    "metal",
    "steel",
    "cement",
    "concrete",
    "bricks",
    "chemical",
    "refinery",
    "oil",
    "gas",
    "mine",
    "mining",
    "salt",
    "machine_building",
    "machinery",
    "metal_processing",
    "oil_refinery",
    "processing",
}


def classify(tags):
    groups, reasons = set(), []
    for tag, value in tags.items():
        if tag not in KEYS:
            continue
        prefix, key = KEYS[tag]
        group = TAG_GROUPS[key].get(value)
        if key == "industrial":
            group = "production_candidate" if value in INDUSTRY else "industrial_unspecified"
        if group:
            groups.add(group)
            reasons.append({"key": tag, "value": value, "group": group, "lifecycle_prefix": prefix})
    return sorted(groups), reasons


def record(o):
    kind = {"n": "node", "w": "way", "r": "relation"}[o.type_str()]
    d = {
        "osm_type": kind,
        "osm_id": o.id,
        "osm_key": f"{kind}/{o.id}",
        "tags": dict(o.tags),
        "version": o.version,
        "timestamp": str(o.timestamp),
        "visible": o.visible,
    }
    if kind == "way":
        d["node_refs"] = [n.ref for n in o.nodes]
    elif kind == "relation":
        d["members"] = [
            {"type": {"n": "node", "w": "way", "r": "relation"}[m.type], "ref": m.ref, "role": m.role}
            for m in o.members
        ]
    return d


def write_subset(source, destination, selected):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with osmium.BackReferenceWriter(
        str(destination), str(source), remove_tags=False, relation_depth=8
    ) as writer:
        for o in osmium.FileProcessor(str(source)).with_filter(
            osmium.filter.IdFilter({key[1] for key in selected})
        ):
            if (o.type_str(), o.id) in selected:
                writer.add(o)


def read_geometries(path, wanted):
    factory = osmium.geom.GeoJSONFactory()
    objects, geometries = {}, {}
    for item in osmium.FileProcessor(str(path)).with_locations().with_areas():
        if item.is_area():
            key = ("w" if item.from_way() else "r", item.orig_id())
            if key in wanted:
                try:
                    geometries[key] = shape(json.loads(factory.create_multipolygon(item)))
                except (RuntimeError, ValueError):
                    continue
        else:
            key = (item.type_str(), item.id)
            if key in wanted:
                objects[key] = record(item)
                if item.is_node() and item.location.valid():
                    geometries[key] = Point(item.location.lon, item.location.lat)
    return objects, geometries


def find_boundary(path, stage):
    boundaries = [
        ("r", obj.id)
        for obj in osmium.FileProcessor(str(path), osmium.osm.RELATION).with_filter(
            osmium.filter.TagFilter(("ISO3166-2", "RU-ORE"))
        )
        if obj.tags.get("boundary") == "administrative" and obj.tags.get("admin_level") == "4"
    ]
    check(len(boundaries) == 1, "В PBF не найдена единственная административная граница RU-ORE.")
    subset = stage / "boundary.osm.pbf"
    write_subset(path, subset, set(boundaries))
    records, geometries = read_geometries(subset, set(boundaries))
    boundary = geometries.get(boundaries[0])
    check(
        boundary is not None and boundary.is_valid and not boundary.is_empty,
        "Полигон границы RU-ORE не собран из исходных ссылок.",
    )
    (stage / "boundary.json").write_text(
        canonical(dict(records[boundaries[0]], geometry=mapping(boundary))), encoding="utf-8"
    )
    return boundary


def extract_region(path, stage, receipt, data_until, progress):
    progress.start("Поиск границы Оренбургской области")
    boundary = find_boundary(path, stage)
    progress.start("Отбор промышленных тегов в PBF")
    selected = set()
    for obj in osmium.FileProcessor(str(path)).with_filter(osmium.filter.KeyFilter(*KEYS)):
        if classify(dict(obj.tags))[0]:
            selected.add((obj.type_str(), obj.id))
    check(selected, "В PBF отсутствуют элементы по промышленным тегам.")
    subset = stage / "tag-candidates.osm.pbf"
    progress.start("Подготовка PBF со ссылками на узлы и линии")
    write_subset(path, subset, selected)
    progress.start("Сбор геометрии и отбор по границе")
    records, geometries = read_geometries(subset, selected)
    output = stage / "qualified.jsonl"
    counts = Counter()
    with output.open("w", encoding="utf-8") as file, (stage / "unlocated.jsonl").open(
        "w", encoding="utf-8"
    ) as rejected:
        for key in sorted(selected):
            row = records.get(key)
            geometry = geometries.get(key)
            if row is None or geometry is None or geometry.is_empty or not geometry.is_valid:
                rejected.write(canonical(dict(key=key, tags=row["tags"] if row else None)) + "\n")
                counts["unlocated"] += 1
                continue
            if not boundary.intersects(geometry):
                counts["outside"] += 1
                continue
            tags = row["tags"]
            groups, reasons = classify(tags)
            first = next(group for group in GROUP_ROLES if group in groups)
            role = GROUP_ROLES[first]
            if (
                first == "production_candidate"
                and tags.get("man_made") == "works"
                and "industrial_building" not in groups
                and "energy_installation" not in groups
                and not any(reason["lifecycle_prefix"] for reason in reasons)
            ):
                role = "production_site_candidate"
            point = (
                geometry
                if geometry.geom_type == "Point"
                else geometry.intersection(boundary).representative_point()
            )
            osm_key = row["osm_key"]
            row.update(
                geometry=mapping(geometry),
                display_point=mapping(point),
                groups=groups,
                selection_reasons=reasons,
                primary_group=first,
                qualification=dict(role=role, version="osm-tags-automatic-1", activity_verified=False),
                numeric_context_tags={
                    k: v
                    for k, v in tags.items()
                    if any(word in k for word in ("capacity", "output", "employees", "staff"))
                },
                source=dict(
                    catalog_id="SRC-OSM",
                    locator=f'{osm_key}@{row["version"]}',
                    fact_period=None,
                    url=f"https://www.openstreetmap.org/{osm_key}",
                    retrieved_at=receipt["finished_at"],
                    data_until=data_until,
                    dump=receipt["final_url"],
                    dump_sha256=receipt["sha256"],
                ),
            )
            file.write(canonical(row) + "\n")
            counts["selected"] += 1
    (stage / "selection.json").write_text(
        canonical(dict(counts, tag_candidates=len(selected))), encoding="utf-8"
    )
    check(counts["selected"], "В проверенной границе нет объектов с подходящими тегами и геометрией.")
    return output


def install_osm(store, job, report):
    stage = store.var / "runs" / job / "SRC-OSM"
    stage.mkdir(parents=True)
    progress = ImportProgress(stage / "progress.json", report)
    original = stage / "input.osm.pbf"
    receipt = download(DUMP, original, progress, limit=2 * 1024**3, ranges=True)
    checksum = small_response(receipt["final_url"] + ".md5", stage / "publisher.md5", limit=1024)
    check(
        re.fullmatch(rb"[0-9a-fA-F]{32}[ \t]+[^\r\n]+[\r\n]*", checksum) is not None
        and checksum.split()[0].decode().lower() == receipt["md5"],
        "MD5 PBF отличается от опубликованной.",
    )
    with osmium.io.Reader(str(original), osmium.osm.NOTHING) as reader:
        timestamp = reader.header().get("osmosis_replication_timestamp")
    check(timestamp, "В PBF отсутствует отметка времени набора.")
    output = extract_region(original, stage, receipt, observed_at(timestamp), progress)
    package = build_package(output, stage)
    return publish_install(store, "SRC-OSM", package, progress)
