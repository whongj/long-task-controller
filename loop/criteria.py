"""Canonicalize the immutable part of a Loop 1.2 criterion list."""
import hashlib
import json
import re

from loop_io import insist


def loop_canonical(rows):
    """Controller v1.2 preserves property order and the original Unicode code points."""
    raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    for code in (0x85, 0x2028, 0x2029):
        raw = raw.replace(chr(code), "\\u%04x" % code)
    return raw


def loop_digest(rows):
    return hashlib.sha256(loop_canonical(rows).encode()).hexdigest()


def loop_criteria(rows):
    insist(isinstance(rows, list) and rows, "targetCriteria must contain at least one criterion")
    result, seen = [], set()
    for row in rows:
        fields = {}
        for key in ("criterionId", "description", "validatorRef"):
            insist(isinstance(row, dict) and key in row, f"criterion.{key} is required")
            text = row[key]
            insist(isinstance(text, str) and text.strip(), f"criterion.{key} must be a non-empty string")
            insist(not re.search(r"[\ud800-\udfff]", text), f"criterion.{key} contains an unpaired surrogate")
            fields[key] = text
        identity = fields["criterionId"]
        insist(identity not in seen, "duplicate criterionId: " + identity)
        seen.add(identity)
        result.append(fields)
    return result
