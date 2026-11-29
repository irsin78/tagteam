"""Grade ladder: which (model, effort) cells qualify for a grade, which one a grade picks, and a cell's own grade.

Pure functions over the models.json dict and Artificial Analysis values; route.py and models_collect.py import them.

models.json `grading`:
  efforts  the efforts a grade may pick by itself (xhigh and max only by a raise or a user pin)
  floors   minimum AA index per grade (D has none)
  bottom   each maker's lowest model
  rules    per grade: min_model {maker: model} (that model or one listed before it), no_bottom (not the bottom model),
           bottom_only (only the bottom model), vendors (makers that have the grade), no_efforts {maker: [efforts]}

Rules are looked up by the model's maker, so a fallback_only partner (agy's Claude models) follows its maker's rules; its
`cli_id` names the registered model it stands for. A cell with no AA index is judged by its committed models.json grade.

Pick for a grade: among the eligible cells, the lowest AA cost_per_task; ties: higher index, then models.json order.
Cells whose cost is unknown only when no eligible cell has one (higher index first, then models.json order), and cells with
no index last: in the order of the vendor's defaults ladder, then the committed grade closest to the requested one, then the
weaker model (later in models.json, likely cheaper) at the lower effort.
"""

EFFORTS = ("low", "medium", "high", "xhigh", "max")
GRADE_ORDER = ("S", "A", "B", "C", "D")  # highest first
DEFAULT_EFFORTS = ("low", "medium", "high")


def rank(grade):
    """Higher is stronger: D 0 .. S 4; an unknown or missing grade -1."""
    return len(GRADE_ORDER) - 1 - GRADE_ORDER.index(grade) if grade in GRADE_ORDER else -1


def settings(models):
    return models.get("grading") or {}


def maker(models, mid):
    m = models["models"][mid]
    return m.get("maker") or m["vendor"]


def base_id(models, mid):
    """The registered model a cell stands for: a partner's cli_id when that is registered, else the id itself."""
    cli = models["models"][mid].get("cli_id")
    return cli if cli in models["models"] else mid


def at_least(models, mid, ref):
    """True when `mid` (by its base id) is `ref` or listed before it in models.json (stronger)."""
    order = list(models["models"])
    base = base_id(models, mid)
    return ref in order and base in order and order.index(base) <= order.index(ref)


def aa_value(entries, metric, effort):
    """The Artificial Analysis value of one metric at exactly this effort from a bench.local.json model list, else None."""
    for b in entries or []:
        if isinstance(b, dict) and b.get("source") == "artificial_analysis" and b.get("metric") == metric \
                and b.get("effort") == effort and isinstance(b.get("value"), (int, float)) \
                and not isinstance(b.get("value"), bool):
            return b["value"]
    return None


def cell_values(bench, mid, effort):
    """(index, cost_per_task) of a cell from bench.local.json `models` ({model id: [entries]}); None where unknown."""
    entries = (bench or {}).get(mid)
    return aa_value(entries, "index", effort), aa_value(entries, "cost_per_task", effort)


def eligible(models, mid, effort, grade, index=None, any_effort=False):
    """True when the cell qualifies for `grade`. any_effort=True skips the `efforts` restriction (a user's or a raise's)."""
    g = settings(models)
    if grade not in GRADE_ORDER:
        return False
    if not any_effort and effort not in g.get("efforts", DEFAULT_EFFORTS):
        return False
    model = models["models"][mid]
    if index is None:
        if rank((model.get("grades") or {}).get(effort)) < rank(grade):
            return False
    else:
        floor = (g.get("floors") or {}).get(grade)
        if floor is not None and index < floor:
            return False
    rule = (g.get("rules") or {}).get(grade) or {}
    who = maker(models, mid)
    if "vendors" in rule and who not in rule["vendors"]:
        return False
    if effort in ((rule.get("no_efforts") or {}).get(who) or []):
        return False
    bottom = (g.get("bottom") or {}).get(who) == base_id(models, mid)
    if (rule.get("no_bottom") and bottom) or (rule.get("bottom_only") and not bottom):
        return False
    floor_model = (rule.get("min_model") or {}).get(who)
    return not floor_model or at_least(models, mid, floor_model)


def cell_grade(models, mid, effort, index=None):
    """The highest grade the cell qualifies for (efforts outside `efforts` included), else None. No index: the committed grade."""
    if index is None:
        return (models["models"][mid].get("grades") or {}).get(effort)
    for grade in GRADE_ORDER:
        if eligible(models, mid, effort, grade, index, any_effort=True):
            return grade
    return None


def ladder(models, vendor, grade):
    """The committed defaults[vendor][grade] as (model, effort) pairs, registered models only."""
    out = []
    for entry in ((models.get("defaults") or {}).get(vendor) or {}).get(grade) or []:
        mid, _, effort = str(entry).rpartition(":")
        if mid in models["models"]:
            out.append((mid, effort))
    return out


def pick(models, cells, grade, values, order_hint=(), any_effort=False):
    """The cell a grade picks among `cells` [(model, effort)], or None.

    values: {(model, effort): (index, cost)}; a missing cell counts as unknown. order_hint: (model, effort) pairs (the
    defaults ladder) that order the cells with no index."""
    order = {mid: i for i, mid in enumerate(models["models"])}
    hint = {c: i for i, c in enumerate(order_hint)}
    costed, indexed, unknown = [], [], []
    for c in dict.fromkeys(tuple(c) for c in cells):
        mid, effort = c
        idx, cost = values.get(c, (None, None))
        if not eligible(models, mid, effort, grade, idx, any_effort):
            continue
        pos = order.get(mid, len(order))
        step = EFFORTS.index(effort) if effort in EFFORTS else len(EFFORTS)
        if idx is not None and cost is not None:
            costed.append(((cost, -idx, pos, step), c))
        elif idx is not None:
            indexed.append(((-idx, pos, step), c))
        else:
            above = rank((models["models"][mid].get("grades") or {}).get(effort)) - rank(grade)
            unknown.append(((hint.get(c, len(hint)), above, -pos, step), c))
    for tier in (costed, indexed, unknown):
        if tier:
            return min(tier)[1]
    return None


def vendor_cells(models, vendor):
    """Every registered (model, effort) whose vendor is `vendor` (fallback_only partners included, candidates not)."""
    return [(mid, e) for mid, m in models["models"].items() if m["vendor"] == vendor and not m.get("candidate")
            for e in EFFORTS if e in (m.get("grades") or {})]


def bench_ladder(models, bench, vendor, grade):
    """Every cell of the vendor eligible for the grade, best pick first (the defaults ladder computed from a bench)."""
    cells = vendor_cells(models, vendor)
    values = {c: cell_values(bench, *c) for c in cells}
    out = []
    while True:
        best = pick(models, [c for c in cells if c not in out], grade, values, ladder(models, vendor, grade))
        if best is None:
            return out
        out.append(best)


def bench_grades(models, bench):
    """{model: {effort: grade}} for every registered cell: computed where the bench has an index, else the committed grade."""
    return {mid: {e: cell_grade(models, mid, e, cell_values(bench, mid, e)[0]) for e in EFFORTS if e in (m.get("grades") or {})}
            for mid, m in models["models"].items()}


def bench_picks(models, bench):
    """{vendor: {grade: "model:effort"}}: what each vendor's grade picks from a bench (no availability, plan or exhaustion)."""
    out = {}
    for vendor in models.get("vendors") or {}:
        cells = [c for c in vendor_cells(models, vendor) if not models["models"][c[0]].get("fallback_only")]
        values = {c: cell_values(bench, *c) for c in cells}
        for grade in GRADE_ORDER:
            best = pick(models, cells, grade, values, ladder(models, vendor, grade))
            if best:
                out.setdefault(vendor, {})[grade] = "%s:%s" % best
    return out
