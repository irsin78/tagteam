"""Manually update this project's routing grades and candidate order from Artificial Analysis.

Index v5.1 minimums are S 58, A 54, B 40, C 28; D has no score floor.
S is only for each maker's top model (Claude Opus 5.6, GPT 6.3 Astra,
Gemini 4 Carbon) at high effort or above. A excludes the model that serves B
(Claude Sonnet, GPT 6.2 Sol, Gemini Helium), so A goes to a stronger model.
B has no restriction besides the score and the low rule below. C excludes
each maker's bottom model and Google's own models. D is only the bottom
Claude or OpenAI model above low.
These restrictions are represented by the installed model policy's explicit
exclusions, including for partner entries. Low cells are excluded too: where
low would be the cheapest pick, the grade takes the same model at medium,
except when a higher grade already picks that medium cell. Then the grade
stays at low (at present only C with Claude Sonnet 5.6). Model grades cover
every registered effort, but automatic grade selection uses only the
configured efforts (grading.efforts). Claude Fable 5.2 is a `candidate`: it keeps its installed grades,
is not scored here and is never chosen automatically.
These are the conditions of the current model set. Choose them again at each
model update; they are not permanent rules.

Match the AA creator name, the slug obtained from the model ID (or the
partner's CLI ID) with dots replaced by hyphens, and the exact effort.
An absent score retains the installed grade. Known scores with costs rank
by ascending cost per task, descending score, registration order, then
effort. Known scores without costs follow in descending score order with
the same tie-breaks. Unscored cells come last in installed ladder order,
then closest grade, weaker model and lower effort. No metrics are saved.
"""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile

import grading
import models_collect

CREATORS = {"claude": "Anthropic", "openai": "OpenAI", "google": "Google"}
INDEX_VERSION = 5.1
FLOORS = {"S": 58, "A": 54, "B": 40, "C": 28}
KEY_VAR = "TAGTEAM_AA_API_KEY"


def confirms_index(value):
    """True only for the supported AA Index version as a JSON number (never a bool or a string)."""
    return type(value) in (int, float) and value == INDEX_VERSION


def metric(value):
    if type(value) in (int, float) and 0 <= value < math.inf:
        return value
    return None


def matched_cells(models, rows):
    lookup = {}
    for row in models_collect.aa_entries(rows):
        key = (row["creator"], row["base"], row["effort"])
        index, cost = metric(row["index"]), metric(row["cost"])
        if index is not None:
            lookup.setdefault(key, set()).add((index, cost))
    values = {}
    total = 0
    for mid, model in models["models"].items():
        if model.get("candidate"):
            continue
        creator = CREATORS.get(model.get("maker", model["vendor"]))
        slug = model.get("cli_id", mid).replace(".", "-")
        for effort in model["grades"]:
            total += 1
            hits = lookup.get((creator, slug, effort), set())
            if len(hits) > 1:
                raise ValueError("ambiguous metric for %s:%s" % (mid, effort))
            if hits:
                values[mid, effort] = next(iter(hits))
    return values, total


def calculate(models, values):
    override = {"schema": 1, "base_fingerprint": grading.base_fingerprint(models)}
    policy = models.get("grading", {})
    excluded = {grade: set(cells) for grade, cells in policy.get("excluded", {}).items()}
    grades = {}
    for (mid, effort), (index, _) in values.items():
        entry = "%s:%s" % (mid, effort)
        grade = next((g for g in grading.GRADE_ORDER if index >= FLOORS.get(g, 0)
                      and entry not in excluded.get(g, ())), None)
        if grade != grading.cell_grade(models, mid, effort):
            grades.setdefault(mid, {})[effort] = grade
    if grades:
        override["grades"] = grades
    effective = grading.apply_override(models, override)

    defaults = {}
    order = {mid: pos for pos, mid in enumerate(models["models"])}
    for vendor in models["vendors"]:
        cells = [(mid, effort) for mid, info in models["models"].items()
                 if info["vendor"] == vendor and not info.get("candidate")
                 for effort in grading.EFFORTS if effort in info["grades"]]
        for grade in grading.GRADE_ORDER:
            base = grading.ladder(models, vendor, grade)
            hint = {cell: pos for pos, cell in enumerate(base)}
            candidates = [cell for cell in cells if grading.eligible(effective, *cell, grade, any_effort=True)]
            if not any(cell in values for cell in (*base, *candidates)):
                continue

            def priority(cell):
                mid, effort = cell
                pos = order[mid]
                step = grading.EFFORTS.index(effort)
                if cell in values:
                    index, cost = values[cell]
                    return (1, -index, pos, step) if cost is None else (0, cost, -index, pos, step)
                return (2, hint.get(cell, len(hint)), grading.rank(grading.cell_grade(models, *cell)), -pos, step)

            automatic = policy.get("efforts", grading.DEFAULT_EFFORTS)
            new = sorted((cell for cell in candidates if cell[1] in automatic), key=priority)
            for effort in grading.EFFORTS:
                if effort in automatic:
                    continue
                pinned = [cell for cell in candidates if cell[1] == effort]
                pinned_base = sorted(pinned, key=lambda c: (
                    grading.rank(grading.cell_grade(effective, *c)), -order[c[0]]))
                pinned_order = sorted(pinned, key=priority)
                if pinned_order != pinned_base:
                    new.extend(pinned_order)
            if new != base:
                defaults.setdefault(vendor, {})[grade] = ["%s:%s" % cell for cell in new]
    if defaults:
        override["defaults"] = defaults
    return override


def snapshot(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def replace_file(path, data):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".models-override-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def validated_base(raw):
    if raw is None:
        raise ValueError("installed models.json is missing")
    models = json.loads(raw)
    if not isinstance(models, dict) or not isinstance(models.get("models"), dict) \
            or not isinstance(models.get("vendors"), dict):
        raise ValueError("models.json must contain models and vendors objects")
    for mid, model in models["models"].items():
        if not isinstance(model, dict) or model.get("vendor") not in models["vendors"] \
                or not isinstance(model.get("grades"), dict) or any(
                    effort not in grading.EFFORTS or (grade is not None and grade not in grading.GRADE_ORDER)
                    for effort, grade in model["grades"].items()):
            raise ValueError("invalid models.json model %s" % mid)
    return models


def update(project, cdir, key, timeout):
    base_path = cdir / "models.json"
    path = cdir / grading.OVERRIDE_FILE
    if base_path.is_symlink() or path.is_symlink():
        raise ValueError("models.json and %s must be project files" % path.name)
    raw, previous = snapshot(base_path), snapshot(path)
    models = validated_base(raw)
    old = models
    stale = False
    if previous is not None:
        try:
            stored = json.loads(previous)
            grading.validate_override_shape(stored)
            stale = stored["base_fingerprint"] != grading.base_fingerprint(models)
            if not stale:
                old = grading.apply_override(models, stored)
        except ValueError as exc:
            raise ValueError("invalid %s (%s). Fix the file or revert its changes, then rerun" % (path, exc)) from exc
    status, response = models_collect.fetch_aa(key, timeout)
    if status["status"] != "ok" or response is None:
        raise ValueError("AA lookup failed: %s" % status.get("detail", "no response"))
    if not confirms_index(response["index_version"]):
        raise ValueError("AA response does not confirm supported Index v%s" % INDEX_VERSION)
    values, total = matched_cells(models, response["rows"])
    if not values:
        raise ValueError("AA response has no scored cells matching registered models and efforts")
    proposal = calculate(models, values)
    effective = grading.apply_override(models, proposal)

    lock_id = hashlib.sha256(os.fsencode(os.path.normcase(str(cdir)))).hexdigest()
    with models_collect.machine_lock(models_collect.tagteam_home(), "models-override-" + lock_id + ".lock") as held:
        if not held:
            raise OSError("could not lock the project routing update")
        if base_path.is_symlink() or path.is_symlink() or snapshot(base_path) != raw or snapshot(path) != previous:
            raise ValueError("models.json or %s changed during lookup; rerun the command" % path.name)
        changed = old != effective
        if changed or stale:
            replace_file(path, proposal)
    print("Project %s | installed routing base %s (%s)" %
          (project.name, models.get("updated", "undated"), proposal["base_fingerprint"]))
    print("%d scored cells applied; %d cells use installed grades" % (len(values), total - len(values)))
    if not changed and not stale:
        print("Routing settings already match. No file written.")
        return
    if stale and not changed:
        print("Refreshed the base fingerprint. Routing grades and order already match the installed base.")
    for mid, model in effective["models"].items():
        for effort, grade in model["grades"].items():
            before = grading.cell_grade(old, mid, effort)
            if before != grade:
                print("%s:%s grade %s -> %s" % (mid, effort, before, grade))
    for vendor in models["vendors"]:
        for grade in grading.GRADE_ORDER:
            before = grading.ladder(old, vendor, grade)
            after = grading.ladder(effective, vendor, grade)
            if before != after:
                print("%s grade %s order: %s -> %s" % (vendor, grade,
                      ", ".join("%s:%s" % c for c in before) or "(empty)",
                      ", ".join("%s:%s" % c for c in after) or "(empty)"))
    print("Applied in this project. Saved %s" % path)
    print("Review %s in the project Git working tree." % path.relative_to(project))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manually refresh the installed project's routing settings from AA.")
    parser.add_argument("--timeout", type=float, default=30, help="AA request timeout in seconds")
    args = parser.parse_args(argv)
    key = os.environ.get(KEY_VAR, "").strip()
    project = Path.cwd().resolve()
    cdir = Path(__file__).resolve().parent
    try:
        installed = project / ".claude" / "tagteam"
        if cdir != installed or any(os.environ.get(var) and Path(os.environ[var]).resolve() != expected
                                    for var, expected in (("TAGTEAM_ROOT", project), ("TAGTEAM_CONFIG_DIR", cdir))):
            raise ValueError("run the installed script from its own project root")
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ValueError("--timeout must be positive and finite")
        if not key:
            raise ValueError("set %s before running the manual update" % KEY_VAR)
        update(project, cdir, key, args.timeout)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        detail = str(exc)
        if key:
            detail = detail.replace(key, "***")
        print("Project %s: update failed: %s. Existing settings retained." % (project.name, detail),
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
