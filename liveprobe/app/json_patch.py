"""Encode Kubernetes JSON Patch bodies using the API server's string escapes."""
import json


_GO_JSON_ESCAPES = str.maketrans({
    "<": r"\u003c",
    ">": r"\u003e",
    "&": r"\u0026",
    "\u2028": r"\u2028",
    "\u2029": r"\u2029",
})


def encode_json_patch(operations: list[dict]) -> str:
    # The server's JSON Patch library compares compacted JSON bytes for leaves.
    return json.dumps(operations, ensure_ascii=False).translate(_GO_JSON_ESCAPES)
