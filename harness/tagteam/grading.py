"""Read source-independent routing grades and candidate order."""

import hashlib
import json
import re
from copy import deepcopy

EFFORTS = ("low", "medium", "high", "xhigh", "max")
GRADE_ORDER = ("S", "A", "B", "C", "D")
DEFAULT_EFFORTS = ("low", "medium", "high")
OVERRIDE_FILE = "models.override.json"


def rank(grade):
    """Higher is stronger: D 0 .. S 4. An unknown or missing grade is -1."""
    return len(GRADE_ORDER) - 1 - GRADE_ORDER.index(grade) if grade in GRADE_ORDER else -1


def cell_grade(models, mid, effort):
    return models["models"][mid]["grades"].get(effort)


def eligible(models, mid, effort, grade, any_effort=False):
    if grade not in GRADE_ORDER or rank(cell_grade(models, mid, effort)) < rank(grade):
        return False
    policy = models.get("grading", {})
    return (any_effort or effort in policy.get("efforts", DEFAULT_EFFORTS)) and (
        "%s:%s" % (mid, effort) not in policy.get("excluded", {}).get(grade, []))


def ladder(models, vendor, grade):
    """The defaults[vendor][grade] ladder as (model, effort) pairs."""
    entries = models.get("defaults", {}).get(vendor, {}).get(grade, [])
    return [tuple(entry.rsplit(":", 1)) for entry in entries]


def pick(models, cells, grade, order_hint=(), any_effort=False):
    """Pick a usable cell from the ladder, then the closest grade, weaker model and lower effort."""
    order = {mid: i for i, mid in enumerate(models["models"])}
    hint = {cell: i for i, cell in enumerate(dict.fromkeys(order_hint))}
    candidates = [c for c in cells if eligible(models, *c, grade, any_effort)]
    return min(candidates, default=None, key=lambda c: (
        hint.get(c, len(hint)), rank(cell_grade(models, *c)), -order[c[0]], EFFORTS.index(c[1])))


def base_fingerprint(models):
    """Hash routing settings, preserving the order of model and vendor registrations and arrays."""
    keys = ("schema", "grading", "vendors", "hosts", "roles", "defaults", "orchestrators", "models")
    data = {key: models[key] for key in keys if key in models}
    for key in ("vendors", "models"):
        data[key] = list(data[key].items())
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_override_shape(override):
    if not isinstance(override, dict):
        raise ValueError("expected a JSON object")
    unknown = override.keys() - {"schema", "base_fingerprint", "grades", "defaults"}
    if unknown:
        raise ValueError("unknown field %s" % sorted(unknown)[0])
    if type(override.get("schema")) is not int or override["schema"] != 1:
        raise ValueError("schema must be 1")
    fingerprint = override.get("base_fingerprint")
    if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
        raise ValueError("base_fingerprint must be a SHA-256 hex digest")
    for field in ("grades", "defaults"):
        if not isinstance(override.get(field, {}), dict):
            raise ValueError("%s must be an object" % field)
    for mid, grades in override.get("grades", {}).items():
        if not mid or not isinstance(grades, dict):
            raise ValueError("grades.%s must map efforts to grades" % mid)
        for effort, grade in grades.items():
            if effort not in EFFORTS or (grade is not None and grade not in GRADE_ORDER):
                raise ValueError("invalid grades.%s.%s" % (mid, effort))
    for vendor, ladders in override.get("defaults", {}).items():
        if not vendor or not isinstance(ladders, dict):
            raise ValueError("defaults.%s must map grades to ladders" % vendor)
        for grade, entries in ladders.items():
            field = "defaults.%s.%s" % (vendor, grade)
            if grade not in GRADE_ORDER or not isinstance(entries, list):
                raise ValueError("%s must name a grade and contain a candidate array" % field)
            for entry in entries:
                mid, _, effort = entry.rpartition(":") if isinstance(entry, str) else ("", "", "")
                if not mid or effort not in EFFORTS:
                    raise ValueError("%s has invalid candidate %r" % (field, entry))
            if len(set(entries)) != len(entries):
                raise ValueError("%s contains a duplicate candidate" % field)


def apply_override(models, override):
    """Return patched routing data after validating every field against the installed base."""
    validate_override_shape(override)
    if override["base_fingerprint"] != base_fingerprint(models):
        raise ValueError("base_fingerprint does not match installed models.json")
    effective = deepcopy(models)
    for mid, grades in override.get("grades", {}).items():
        if mid not in models["models"]:
            raise ValueError("grades.%s must name a registered model" % mid)
        available = effective["models"][mid]["grades"]
        for effort, grade in grades.items():
            if effort not in available:
                raise ValueError("invalid grades.%s.%s" % (mid, effort))
            available[effort] = grade

    for vendor, ladders in override.get("defaults", {}).items():
        if vendor not in models["vendors"]:
            raise ValueError("defaults.%s must name a registered vendor" % vendor)
        for grade, entries in ladders.items():
            field = "defaults.%s.%s" % (vendor, grade)
            for entry in entries:
                mid, _, effort = entry.rpartition(":")
                model = effective["models"].get(mid, {})
                if (model.get("vendor") != vendor or model.get("candidate")
                        or not eligible(effective, mid, effort, grade, any_effort=True)):
                    raise ValueError("%s has ineligible candidate %r" % (field, entry))
            effective.setdefault("defaults", {}).setdefault(vendor, {})[grade] = entries
    return effective
