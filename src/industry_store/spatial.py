"""Intersection of the rectangular viewport with the supported GeoJSON types."""
import json


def intersects(payload, west, south, east, north):
    if payload is None:
        return False
    geometry = json.loads(payload)

    def inside(point):
        return west <= point[0] <= east and south <= point[1] <= north

    def edge_crosses(a, b):
        start, end = 0.0, 1.0
        for anchor, target, low, high in zip(a, b, (west, south), (east, north)):
            delta = target - anchor
            if delta == 0:
                if not low <= anchor <= high:
                    return False
                continue
            left, right = sorted(((low - anchor) / delta, (high - anchor) / delta))
            start, end = max(start, left), min(end, right)
            if start > end:
                return False
        return True

    def contains_corner(ring):
        crossings = 0
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            if (y1 > south) != (y2 > south):
                crossings += west < x1 + (south - y1) * (x2 - x1) / (y2 - y1)
        return bool(crossings % 2)

    coords = geometry["coordinates"]
    if geometry["type"] == "Point":
        return inside(coords)
    polygons = [coords] if geometry["type"] == "Polygon" else coords
    return any(
        any(edge_crosses(a, b) for ring in polygon for a, b in zip(ring, ring[1:]))
        or (contains_corner(polygon[0]) and not any(map(contains_corner, polygon[1:])))
        for polygon in polygons
    )
