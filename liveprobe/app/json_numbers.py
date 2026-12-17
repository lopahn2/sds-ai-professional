"""JSON for PostgreSQL: one serializer for both databases, importable without the Core database module."""
import json
import math


def _finite(value):
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item) for item in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value


def dump_json(value) -> str:
    """JSON for the database. PostgreSQL refuses NaN and Infinity, and one such number must not lose the whole row."""
    try:
        return json.dumps(value, allow_nan=False)
    except ValueError:
        return json.dumps(_finite(value), allow_nan=False)
