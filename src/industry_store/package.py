"""Validation shared by source packages."""
import math


class PackageError(ValueError):
    pass


def check(condition, message):
    if not condition:
        raise PackageError(message)


def position(point):
    return (isinstance(point, list) and len(point) == 2
            and all(type(v) in (float, int) and math.isfinite(v) for v in point)
            and abs(point[0]) <= 180 and abs(point[1]) <= 90)


def valid_geometry(value):
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    coords = value.get("coordinates")
    if value.get("type") == "Point":
        return position(coords)
    return (value.get("type") == "Polygon" and isinstance(coords, list) and bool(coords)
            and all(isinstance(r, list) and len(r) >= 4 and r[0] == r[-1]
                    and all(position(p) for p in r) for r in coords))

