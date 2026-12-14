"""Normalize one qualified OSM JSONL row for a future portable import."""
import hashlib

from .package import valid_geometry
from .store import canonical

# Roles fixed by osm-qualification-0.1 in the historical slice.
SITE_ROLES = {
    "production_site_candidate", "energy_site_candidate",
    "extraction_site_candidate", "water_site_candidate",
}
KINDS = {
    **dict.fromkeys(SITE_ROLES, "site_candidate"),
    "industrial_territory_context": "industrial_zone",
    "industrial_building_context": "building",
    "energy_installation_context": "installation",
    "extraction_installation_context": "installation",
    "support_installation_candidate": "installation_candidate",
    "pipeline_infrastructure_candidate": "infrastructure_candidate",
    "production_unit_candidate": "production_unit_candidate",
    "service_candidate": "service_candidate",
    "storage_candidate": "storage_candidate",
    "unit_role_unresolved": "unresolved_object",
    "oil_gas_scope_unresolved": "unresolved_object",
    "oil_gas_process_unit_unresolved": "unresolved_object",
    "production_object_scale_unresolved": "unresolved_object",
    "activity_scope_unresolved": "unresolved_object",
    "industrial_scope_unresolved": "unresolved_object",
}


def validate_geometry(value, field, *, point_only=False):
    if isinstance(value, dict):
        try:
            if value.get("type") == "Point" and valid_geometry(value):
                return
            if value.get("type") == "MultiPolygon" and not point_only:
                polygons = value.get("coordinates")
                if isinstance(polygons, list) and polygons and all(
                    valid_geometry({"type": "Polygon", "coordinates": polygon})
                    for polygon in polygons
                ):
                    return
        except OverflowError as exc:
            raise ValueError(f"Invalid OSM {field} coordinates") from exc
    raise ValueError(f"Invalid OSM {field}")


def normalize(row, line):
    """Return a portable record. The importer will assign the evidence path."""
    if not isinstance(row, dict):
        raise ValueError("OSM row must be an object")
    if type(line) is not int or line <= 0:
        raise ValueError("OSM line must be a positive integer")

    osm_type, osm_id, version = row.get("osm_type"), row.get("osm_id"), row.get("version")
    if osm_type not in ("node", "way", "relation") or type(osm_id) is not int or osm_id <= 0:
        raise ValueError("Invalid OSM identity")
    key = f"{osm_type}/{osm_id}"
    if row.get("osm_key") != key:
        raise ValueError("Conflicting OSM key")
    if type(version) is not int or version <= 0:
        raise ValueError("Invalid OSM version")

    source = row.get("source")
    if not isinstance(source, dict) or source.get("catalog_id") != "SRC-OSM":
        raise ValueError("Expected OSM source SRC-OSM")
    if "fact_period" not in source or source["fact_period"] is not None:
        raise ValueError("Expected a null OSM source fact period")
    if source.get("locator") != f"{key}@{version}":
        raise ValueError("Source locator does not match OSM identity")
    for field in ("url", "retrieved_at", "data_until"):
        if not isinstance(source.get(field), str) or not source[field].strip():
            raise ValueError(f"Invalid OSM source {field}")

    qualification = row.get("qualification")
    role = qualification.get("role") if isinstance(qualification, dict) else None
    if not isinstance(role, str) or role not in KINDS:
        raise ValueError("Unknown OSM qualification role")
    tags = row.get("tags")
    if not isinstance(tags, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in tags.items()
    ):
        raise ValueError("OSM tags must be strings")
    numeric_tags = row.get("numeric_context_tags")
    if not isinstance(numeric_tags, dict):
        raise ValueError("OSM numeric_context_tags must be an object")

    geometry, display_point = row.get("geometry"), row.get("display_point")
    validate_geometry(geometry, "geometry")
    validate_geometry(display_point, "display point", point_only=True)
    longitude, latitude = display_point["coordinates"]

    claims = []
    for tag, value in sorted(tags.items()):
        semantic = "raw_tag_context"
        if tag.startswith("addr:"):
            semantic = "address_unclassified"
        elif tag == "operator":
            semantic = "operator_unverified"
        elif tag == "product":
            semantic = "product_tag_unverified"
        elif tag in numeric_tags:
            semantic = "numeric_context_unclassified"
        claims.append({
            "property": f"osm:{tag}", "raw_value": value, "value": value,
            "semantic_type": semantic, "unit": None, "fact_period": None,
            "evidence": f"{source['locator']}/tags/{tag}",
        })

    raw_row = {**row, "source": {k: v for k, v in source.items() if k != "input"}}
    if "qualification_input" in row:
        qualification_input = row["qualification_input"]
        if not isinstance(qualification_input, dict):
            raise ValueError("OSM qualification_input must be an object")
        raw_row["qualification_input"] = {
            k: v for k, v in qualification_input.items() if k != "path"
        }
    try:
        raw = canonical(raw_row)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid OSM raw JSON: {exc}") from exc

    return dict(
        source_id="SRC-OSM", source_key=key,
        content_sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        normalizer="portable-osm-1", source_version=str(version), region_code="RU-ORE",
        entity_kind=KINDS[role], role=role, display_name=tags.get("name"),
        site_candidate=int(role in SITE_ROLES), longitude=longitude, latitude=latitude,
        geometry_json=canonical(geometry), claims_json=canonical(claims), raw_json=raw,
        evidence_line=line, source_url=source["url"], source_locator=source["locator"],
        acquired_at=source["retrieved_at"], data_until=source["data_until"], fact_period=None,
    )
