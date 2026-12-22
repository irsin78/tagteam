#!/usr/bin/env python3
"""Collect vendor CLI model lists and record availability and diagnostics.

  models_collect.py [--project DIR] [--timeout 60] [--refresh] [--mark-applied]
  models_collect.py --write-bench [--timeout 60] [--refresh]
  models_collect.py --write-available [--timeout 60] [--refresh]
  models_collect.py --from-cache [--project DIR]
  models_collect.py --daily [--timeout 60]      (--weekly: the same, kept for tasks registered before --daily)

The shared CLI caches live in ~/.tagteam/cache/ (or TAGTEAM_HOME/cache/). Expired
entries are refreshed under a machine lock, and --refresh overrides their age.
--from-cache only reads cached listings. The daily job refreshes vendor listings
and updates validated availability in registered projects. Its log is weekly.log.
Exit: 0 collected, 1 vendor or project failure, 2 usage or config error, 3 every
vendor CLI failed.
Config dir: next to this script (TAGTEAM_CONFIG_DIR in tests).
"""
# The installer reads this line to decide whether a copy in ~/.tagteam/bin/ is older than the project's collector.
# 4: CLI-only scheduler. Keep the line bare: the installer matches it whole.
COLLECTOR_SCHEMA = 4

import argparse
import contextlib
import errno
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import state as statelib  # noqa: E402  (`state` is a local name in main; the only module copied beside the daily job's copy)

EFFORTS = ["low", "medium", "high", "xhigh", "max"]
SUFFIX = re.compile(r"^(.*)-(%s)$" % "|".join(EFFORTS))
AA_URL = "https://artificialanalysis.ai/api/v2/language/models/free"

AA_MAX_PAGES = 10


NAME_EFFORT = re.compile(r"\(([^)]*)\)\s*$")
LABEL_SUFFIX = re.compile(r"\s*\((?:%s)\)$" % "|".join(e.title() for e in EFFORTS), re.I)
CACHE_SCHEMA = 1
CACHE_MAX_AGE_DAYS = 6
LOCK_NAME = "refresh.lock"
REGISTRY_LOCK = "registry.lock"  # the installer takes the same lock around every change of projects.json
ATTEMPTS_FILE = "attempts.json"
KEY_VAR = "TAGTEAM_AA_API_KEY"
LOCK_WAIT_SECONDS = 5 * 60      # how long to wait for another refresh before reading the cache as it is
LOCK_POLL_SECONDS = 5
PROJECT_TIMEOUT = 120           # --daily: seconds one project's --from-cache run may take
# --daily -> each project's --from-cache run: the vendors whose listing this run refreshed, space-separated. Only those get
# their `available` list written; a vendor whose refresh failed keeps the list it had. An environment variable, not a
# flag, so that a project collector older than schema 3 ignores it instead of failing on an unknown argument.
WRITE_AVAILABLE_VAR = "TAGTEAM_WRITE_AVAILABLE"
LEGACY_PROJECT_VAR = "TAGTEAM_LEGACY_COLLECTOR"
SCHEMA_LINE = re.compile(r"^COLLECTOR_SCHEMA = (\d+)$", re.M)
# Change kinds that only reflect a CLI listing. The daily job writes the listing into models.local.json, so these never
# reach a proposal (compare() still reports them). missing_registered and efforts_dropped stay: they concern models.json.
AVAILABILITY_KINDS = ("now_available", "no_longer_available")
ISO = "%Y-%m-%dT%H:%M:%SZ"
# CLI executable per vendor when no models.json is at hand (the daily job's copy in ~/.tagteam/bin/ has none).
DEFAULT_CLI = {"claude": "claude", "openai": "codex", "google": "agy"}


def cli_id(mid, m):
    """The name the vendor CLI knows the model by (an id like claude-opus-5-5@agy has its own)."""
    return m.get("cli_id") or mid


def efforts_of(model):
    """Efforts a registered model offers: the keys of its grades table, in EFFORTS order."""
    keys = list(model.get("grades") or {})
    return sorted(keys, key=lambda e: EFFORTS.index(e) if e in EFFORTS else len(EFFORTS))


# A model id a CLI may list: a letter or digit first, then letters, digits and . _ : @ / -. A blank or otherwise malformed
# entry (agy printing "\tPlease sign in" with exit 0) is dropped; a listing left with no id is an error.
VALID_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/-]*")


HEADER_IDS = {"id", "model", "model id", "name"}  # a table header row some CLI versions may print


def valid_id(value):
    return isinstance(value, str) and VALID_ID.fullmatch(value) is not None


def parse_codex(text, models=None):
    """slug -> {"efforts", "label"} for models with visibility list; ultra is never offered."""
    out = {}
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("models"), list)             or not all(isinstance(m, dict) for m in data["models"]):
        raise ValueError("unexpected codex payload: need an object with a models list of objects")
    for m in data["models"]:
        if m.get("visibility") == "list" and valid_id(m.get("slug")):
            levels = [x.get("effort") for x in m.get("supported_reasoning_levels") or []]
            out[m["slug"]] = {"efforts": [e for e in levels if e in EFFORTS], "label": m.get("display_name", "")}
    return list(out), out


def parse_agy(text, models=None):
    ids, models = [], {}
    for line in text.splitlines():
        if "\t" not in line:
            continue
        cid, label = (p.strip() for p in line.split("\t", 1))
        if not valid_id(cid) or cid.lower() in HEADER_IDS:
            continue
        ids.append(cid)
        hit = SUFFIX.match(cid)
        base, effort = (hit.group(1), hit.group(2)) if hit else (cid, None)
        entry = models.setdefault(base, {"efforts": [], "label": LABEL_SUFFIX.sub("", label) if hit else label})
        if effort and effort not in entry["efforts"]:
            entry["efforts"].append(effort)
    return ids, models


CLAUDE_SPECIAL = {"best", "default", "opusplan"}


def claude_family(mid, model):
    """Model family as /model names it: `family` in models.json, else the second part of the id (claude-opus-5-6 -> opus)."""
    return model.get("family") or (mid.split("-")[1] if mid.count("-") >= 1 else mid)


def parse_claude_families(text):
    """`claude -p /model --output-format json` lists the aliases this account may use: the model families, sorted."""
    data = json.loads(text)
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, str):
        raise ValueError("unexpected /model output: no text result")
    hit = re.search(r"Available:\s*(.+)", result)
    if not hit:
        raise ValueError("unexpected /model output: no 'Available:' list")
    families = set()
    for token in hit.group(1).split(","):
        token = re.sub(r"\[1m\]$", "", token.strip().rstrip(".").lower())
        if re.fullmatch(r"[a-z]+", token) and token not in CLAUDE_SPECIAL:
            families.add(token)
    if not families:
        raise ValueError("unexpected /model output: no model family listed")
    return sorted(families)


def claude_ids(families, models):
    """A registered Claude model counts as offered when its family is listed; Claude Code lists families, not versions."""
    return [mid for mid, m in models["models"].items()
            if m.get("vendor") == "claude" and claude_family(mid, m) in set(families)]


def parse_claude(text, models):
    return claude_ids(parse_claude_families(text), models), {}


# How each vendor CLI is asked for its models. The cached listing is the vendor's own answer and does not depend on a
# project: ids and per-model info for codex and agy, the list of families for claude (a project maps families to ids).
LISTERS = {"openai": ["debug", "models"], "google": ["models"], "claude": ["-p", "/model", "--output-format", "json"]}


def raw_listing(vendor, text):
    if vendor == "claude":
        return {"families": parse_claude_families(text)}
    ids, info = (parse_codex if vendor == "openai" else parse_agy)(text)
    return {"ids": ids, "models": info}


def listing_for(vendor, raw, models):
    """Cached raw listing -> {"ids", "models"} for one project. Raises ValueError when no id is left."""
    if vendor == "claude":
        ids, info = claude_ids(raw["families"], models), {}
    else:
        ids = [i for i in raw["ids"] if valid_id(i)]  # an older cache may hold an entry the parsers now drop
        info = {k: v for k, v in raw["models"].items() if valid_id(k)}
    if not ids:
        raise ValueError("no models parsed from output")
    return {"ids": ids, "models": info}


def resolve_cli(vendor):
    """Command prefix of the vendor CLI, or None. The machine's default executable name is looked up on PATH; no project
    file picks it, because the result goes into a cache every project reads. TAGTEAM_CLI_<VENDOR> (a JSON list) overrides."""
    override = os.environ.get("TAGTEAM_CLI_" + vendor.upper())
    if override:
        try:
            base = json.loads(override)
            if isinstance(base, list) and base and all(isinstance(x, str) for x in base):
                return base
        except ValueError:
            pass
        return None
    exe = shutil.which(DEFAULT_CLI[vendor]) if vendor in DEFAULT_CLI else None
    return [exe] if exe else None


def kill_tree(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run_cli(cmd, timeout, cwd=None, env=None):
    """(returncode, stdout, stderr) or raises subprocess.TimeoutExpired after killing the tree."""
    kw = {} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", cwd=cwd, env=env, **kw)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise
    return proc.returncode, out, err


# Per-project overrides (tests, a manual run): a child of the daily job works on its own project, so it never inherits them.
PROJECT_OVERRIDES = ("TAGTEAM_CONFIG_DIR", "TAGTEAM_STATE_DIR", WRITE_AVAILABLE_VAR, LEGACY_PROJECT_VAR)


def child_env(**extra):
    """The environment of a child process: ours without the Artificial Analysis key, which no child needs, and without
    the per-project overrides, which would send every project's writes to one place."""
    env = {k: v for k, v in os.environ.items() if k != KEY_VAR and k not in PROJECT_OVERRIDES}
    env.update(extra)
    return env


def fetch_vendor(vendor, timeout, home):
    """Ask one vendor CLI for its models. -> (status dict, {"version", "listing"} or None). Machine-level: it reads no
    project file, runs in the machine folder `home` and writes no cache."""
    if vendor not in LISTERS:
        return {"status": "unlisted"}, None
    cli = resolve_cli(vendor)
    if not cli:
        return {"status": "missing"}, None
    args = LISTERS[vendor]
    try:
        os.makedirs(home, exist_ok=True)
        cwd = home
    except OSError:
        cwd = tempfile.gettempdir()
    # The claude child is marked as a worker so that a user-level copy of the role guard records nothing as an
    # orchestrator. /model itself calls no model.
    env = child_env(HARNESS_DELEGATE_RUN="1") if vendor == "claude" else child_env()
    try:
        code, out, err = run_cli(cli + args, timeout, cwd=cwd, env=env)
        if code != 0:
            return {"status": "error", "detail": (err.strip().splitlines() or ["exit %d" % code])[0][:200]}, None
        listing = raw_listing(vendor, out)
    except subprocess.TimeoutExpired:
        return {"status": "error", "detail": "timeout after %ss" % timeout}, None
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return {"status": "error", "detail": ("%s: %s" % (type(exc).__name__, exc))[:200]}, None
    if not (listing.get("ids") or listing.get("families")):
        return {"status": "error", "detail": "no models parsed from output"}, None
    status = {"status": "ok"}
    try:
        status["version"] = run_cli(cli + ["--version"], 10, cwd=cwd, env=env)[1].strip().splitlines()[0][:100]
    except (subprocess.TimeoutExpired, OSError, IndexError):
        pass
    return status, {"version": status.get("version"), "listing": listing}


def compare(vendor, listing, models, local):
    changes = []
    registered = {k: m for k, m in models["models"].items() if m["vendor"] == vendor}
    by_cli = {cli_id(k, m): k for k, m in registered.items()}  # what the CLI lists -> the registered id
    unreg = (models.get("unregistered") or {}).get(vendor) or {}
    orchestrators = models.get("orchestrators") or {}
    had = set(((local.get("available") or {}).get(vendor) or {}).get("ids") or [])
    ids, info = set(listing["ids"]), listing["models"]
    for base, i in info.items():
        if base not in by_cli and base not in unreg and base not in orchestrators:
            changes.append({"kind": "new_model", "vendor": vendor, "id": base, "label": i["label"],
                            "efforts": sorted(i["efforts"], key=EFFORTS.index)})
    for mid, m in registered.items():
        arg = models["vendors"][vendor]["model_arg"]
        cid = cli_id(mid, m)
        cli_ids = sorted({arg.format(model=cid, effort=e) for e in efforts_of(m)})
        now = [c for c in cli_ids if c in ids and c not in had]
        gone = [c for c in cli_ids if c not in ids and c in had]
        for kind, found in (("now_available", now), ("no_longer_available", gone)):
            if found:
                changes.append({"kind": kind, "vendor": vendor, "model": mid, "cli_ids": found})
        if cid in info:
            dropped = [e for e in efforts_of(m) if e not in info[cid]["efforts"]]
            if dropped:
                changes.append({"kind": "efforts_dropped", "vendor": vendor, "model": mid, "efforts": dropped})
        elif vendor == "openai" and not m.get("candidate") \
                and ((local.get("models") or {}).get(mid) or {}).get("enabled") is not False:
            changes.append({"kind": "missing_registered", "vendor": vendor, "model": mid})
    return changes


def aa_fetch_page(page, key, timeout):
    """-> (parsed JSON, response headers with lowercase names). Raises urllib/OS/ValueError errors."""
    req = urllib.request.Request("%s?page=%d" % (AA_URL, page),
                                 headers={"x-api-key": key, "User-Agent": "tagteam-collect"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data, {k.lower(): v for k, v in resp.headers.items()}


def aa_entries(rows):
    """AA rows -> [{creator, base, effort, name, release, index, cost}]; rows without a usable effort are dropped."""
    out = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("slug"):
            raise ValueError("unexpected AA entry")
        hit = NAME_EFFORT.search(row.get("name") or "")
        effort = hit.group(1).split(",")[0].strip().lower() if hit else None
        if effort not in EFFORTS:
            continue
        slug = row["slug"]
        base = slug[:-len(effort) - 1] if slug.endswith("-" + effort) else slug
        ev = row.get("evaluations") or {}
        cost = ((row.get("artificial_analysis_intelligence_index_cost") or {}).get("cost_per_task") or {})
        out.append({"creator": (row.get("model_creator") or {}).get("name"), "base": base, "effort": effort,
                    "name": row.get("name"), "release": row.get("release_date"),
                    "index": ev.get("artificial_analysis_intelligence_index"), "cost": cost.get("total_cost")})
    return out


def fetch_aa(key, timeout):
    """-> (status dict, {"rows", "index_version", "remaining"} or None). The key never reaches the status."""
    rows, version, total, remaining = [], None, None, None
    try:
        for page in range(1, AA_MAX_PAGES + 1):
            data, headers = aa_fetch_page(page, key, timeout)
            if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                raise ValueError("unexpected AA payload")
            metadata = data.get("pagination")
            if not isinstance(metadata, dict):
                raise ValueError("missing AA pagination metadata on page %d" % page)
            number, count, more = (metadata.get(field) for field in ("page", "total_pages", "has_more"))
            if (type(number) is not int or number != page or type(count) is not int or count < page
                    or (total is not None and total != count) or type(more) is not bool or more != (page < count)
                    or (more and not data["data"])):
                raise ValueError("inconsistent AA pagination metadata on page %d" % page)
            total = count
            page_version = data.get("intelligence_index_version")
            if type(page_version) not in (int, float) or not math.isfinite(page_version) \
                    or (version is not None and version != page_version):
                raise ValueError("missing or inconsistent AA Index version on page %d" % page)
            version = page_version
            rows += data["data"]
            limit_header = headers.get("x-ratelimit-remaining")
            if isinstance(limit_header, str) and limit_header.isascii() and limit_header.isdigit() and key not in limit_header:
                remaining = limit_header
            if not more:
                break
        else:
            raise ValueError("still has_more after %d pages" % AA_MAX_PAGES)
        aa_entries(rows)  # shape check: reject a payload the explicit updater cannot read
    except urllib.error.HTTPError as exc:
        detail = "HTTP %d" % exc.code
        if exc.code == 429:
            wait = str((exc.headers.get("Retry-After") if exc.headers else "") or "").strip()
            detail += ", Retry-After %s" % (wait if wait.isdigit() else "?")
        return {"status": "error", "detail": detail}, None
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:  # URLError, timeouts, JSON, bad shapes
        return {"status": "error", "detail": ("%s: %s" % (type(exc).__name__, exc)).replace(key, "***")[:200]}, None
    return {"status": "ok", "index_version": version, "models_seen": len(rows), "remaining": remaining}, \
        {"rows": rows, "index_version": version, "remaining": remaining}


def utcnow():
    return datetime.now(timezone.utc)


def digest(changes, cli):
    body = {"changes": changes, "cli": {v: c["status"] for v, c in sorted(cli.items())}}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def scrub(obj):
    """obj with the Artificial Analysis key (TAGTEAM_AA_API_KEY of this process) replaced by *** in every string.
    Everything this script writes or prints passes through it: a key must never reach a cache, proposal or log."""
    key = os.environ.get(KEY_VAR, "").strip()
    if not key:
        return obj
    if isinstance(obj, str):
        return obj.replace(key, "***")
    if isinstance(obj, list):
        return [scrub(x) for x in obj]
    if isinstance(obj, dict):
        return {scrub(k): scrub(v) for k, v in obj.items()}
    return obj


def write_json(path, data):
    data = scrub(data)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp%d" % os.getpid()
    # non-ASCII text a person wrote stays readable; a lone surrogate (valid in JSON, not in UTF-8) is written as its escape
    with open(tmp, "w", encoding="utf-8", errors="backslashreplace") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def write_diagnostics(path, data):
    """Keep each distinct legacy proposal before replacing it with CLI diagnostics."""
    try:
        prior = Path(path).read_bytes()
    except FileNotFoundError:
        prior = None
    if prior is not None:
        try:
            old = json.loads(prior)
        except ValueError:
            old = None
        if not isinstance(old, dict) or old.get("schema") != 2:
            digest = hashlib.sha256(prior).hexdigest()
            archived = os.path.join(os.path.dirname(path), "model-update-history", digest + ".json")
            os.makedirs(os.path.dirname(archived), exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=os.path.dirname(archived), delete=False) as handle:
                tmp = handle.name
                try:
                    handle.write(prior)
                    handle.close()
                    os.replace(tmp, archived)
                finally:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
    write_json(path, data)


def load(path, required):
    if not os.path.exists(path):
        if required:
            raise ValueError("missing %s" % path)
        return {}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("%s is not a JSON object" % path)
    return data


def log(state, text):
    text = scrub(text)
    try:
        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, "collect.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), text))
    except OSError:
        pass


def load_config(cdir):
    models = load(os.path.join(cdir, "models.json"), True)
    local = load(os.path.join(cdir, "models.local.json"), False)
    for key in ("vendors", "models"):
        if not isinstance(models.get(key), dict):
            raise ValueError("models.json: %r must be an object" % key)
    for mid, m in models["models"].items():
        if not (isinstance(m, dict) and m.get("vendor") in models["vendors"]
                and isinstance(m.get("grades"), dict)):
            raise ValueError("models.json: model %s needs a known vendor and a grades table" % mid)
    if any(not isinstance(v, dict) or "model_arg" not in v for v in models["vendors"].values()):
        raise ValueError("models.json: every vendor needs a model_arg")
    for name, v in models["vendors"].items():
        if "max_effort" in v and v["max_effort"] not in EFFORTS:
            raise ValueError("models.json: vendors.%s.max_effort must be one of %s" % (name, ", ".join(EFFORTS)))
    orchestrators = models.get("orchestrators", {})
    if not isinstance(orchestrators, dict):
        raise ValueError("models.json: 'orchestrators' must be an object")
    for oid, o in orchestrators.items():
        if not (isinstance(o, dict) and o.get("vendor") in models["vendors"] and isinstance(o.get("compare_as"), str)):
            raise ValueError("models.json: orchestrator %s needs a known vendor and a compare_as string" % oid)
    return models, local


def warn(text):
    sys.stderr.write("models_collect: %s\n" % scrub(str(text)))


def tagteam_home():
    """The machine-wide folder: TAGTEAM_HOME, else ~/.tagteam, as an absolute path (children run in other folders)."""
    return os.path.abspath(os.environ.get("TAGTEAM_HOME") or str(Path.home() / ".tagteam"))


def parse_iso(text):
    try:
        return datetime.strptime(text, ISO).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def iso(when=None):
    return (when or utcnow()).strftime(ISO)


def cache_path(home, item):
    return os.path.join(home, "cache", "cli-%s.json" % item)


def read_cache(home, item):
    """The cache entry of one vendor, or None when it is missing or unusable."""
    try:
        entry = load(cache_path(home, item), False)
    except (OSError, ValueError):
        return None
    if entry.get("schema") != CACHE_SCHEMA or parse_iso(entry.get("fetched")) is None:
        return None
    listing = entry.get("listing")
    ok = isinstance(listing, dict) and (
        isinstance(listing.get("families"), list) if item == "claude"
        else isinstance(listing.get("ids"), list) and isinstance(listing.get("models"), dict))
    return entry if ok else None


def write_cache(home, item, entry):
    write_json(cache_path(home, item), dict(entry, schema=CACHE_SCHEMA))


def is_fresh(entry):
    age = utcnow() - parse_iso(entry["fetched"])
    return -timedelta(days=1) <= age <= timedelta(days=CACHE_MAX_AGE_DAYS)  # a far-future stamp is not fresh either


def cache_line(home, items):
    parts = []
    for item in items:
        entry = read_cache(home, item)
        days = None if entry is None else max(0, (utcnow() - parse_iso(entry["fetched"])).days)
        parts.append("%s %s" % (item, "none" if days is None else "%dd" % days))
    return "cache: " + ", ".join(parts)


def try_os_lock(fd):
    """Take an advisory lock on the open file without waiting. True when taken, False when another holder has it."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # byte 0
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


def os_unlock(fd):
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass  # closing the file drops the lock anyway


@contextlib.contextmanager
def machine_lock(home, name, wait=None):
    """Hold an OS-level advisory lock on the file <home>/<name> (fcntl.flock, msvcrt.locking on byte 0). Polls every
    LOCK_POLL_SECONDS for `wait` seconds (default LOCK_WAIT_SECONDS). Yields True (held), False (still taken after the
    wait) or None (the file cannot be locked at all; the caller goes on without). The OS drops the lock when the process
    ends, however it ends, so there is no stale lock to detect; the file itself is never deleted. The installer uses the
    same file names (refresh.lock for the caches, registry.lock for projects.json) and the same kind of lock."""
    wait = LOCK_WAIT_SECONDS if wait is None else wait
    fd, held = None, False
    try:
        os.makedirs(home, exist_ok=True)
        fd = os.open(os.path.join(home, name), os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
        deadline = time.monotonic() + wait
        while True:
            if try_os_lock(fd):
                held = True
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(LOCK_POLL_SECONDS)
    except OSError:
        held = None
    try:
        yield held
    finally:
        if fd is not None:
            if held:
                os_unlock(fd)
            os.close(fd)


def read_attempts(home):
    """{item: {"at", "ts", "status", "detail"?}}: the last fetch attempt of every item, failed or not."""
    try:
        data = load(os.path.join(home, "cache", ATTEMPTS_FILE), False).get("attempts")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record_attempt(home, attempts, item, status):
    entry = {"at": iso(), "ts": time.time(), "status": status.get("status")}
    if status.get("detail"):
        entry["detail"] = status["detail"]
    attempts[item] = entry
    try:
        write_json(os.path.join(home, "cache", ATTEMPTS_FILE), {"schema": CACHE_SCHEMA, "attempts": attempts})
    except OSError as exc:
        warn("cannot record the %s attempt: %s" % (item, exc))


def refresh_item(home, item, timeout):
    """Fetch one item and store it when the fetch worked. -> (status dict, new cache entry or None).
    A cache that cannot be written is a failed refresh: the status says so and nothing is used."""
    status, body = fetch_vendor(item, timeout, home)
    status = scrub(status)
    if body is None:
        return status, None
    entry = scrub(dict(body, schema=CACHE_SCHEMA, fetched=iso()))
    try:
        write_cache(home, item, entry)
    except OSError as exc:
        return {"status": "error", "detail": scrub("cannot write the %s cache: %s" % (item, exc))[:200]}, None
    return status, entry


def refresh_caches(home, items, timeout, force, since):
    """Bring the caches of `items` up to date. -> ({item: (status, entry)} for what this call fetched or what failed, busy).

    An item is stale when it has no usable cache, the cache is older than CACHE_MAX_AGE_DAYS, or `force` is set and
    the cache file was last written before `since` (time.time() at the start of this run: a refresh another process
    finished meanwhile counts). Nothing stale means no lock and no network. Stale items are fetched under
    refresh.lock, after checking again, so two runs that start together fetch once.
    Every attempt is recorded in cache/attempts.json, failed ones too: a stale item whose last attempt is newer than
    `since` is not fetched again, it is reported with the failure the other run saw (the old cache stays on disk).
    busy: the lock stayed taken for LOCK_WAIT_SECONDS and nothing was fetched."""
    def needs(item):
        entry = read_cache(home, item)
        if entry is None:
            return True
        if force:
            try:
                if os.path.getmtime(cache_path(home, item)) < since:
                    return True
            except OSError:
                return True
        return not is_fresh(entry)

    def decide(attempts):
        """{item: None (up to date) | status dict of a failed attempt made since we started | "fetch"}"""
        out = {}
        for item in items:
            if not needs(item):
                out[item] = None
                continue
            a = attempts.get(item)
            seen = isinstance(a, dict) and isinstance(a.get("ts"), (int, float)) and a["ts"] >= since \
                and a.get("status") != "ok"
            out[item] = {k: a[k] for k in ("status", "detail") if k in a} if seen else "fetch"
        return out

    def reused(plan):
        return {i: (d, None) for i, d in plan.items() if isinstance(d, dict)}
    plan = decide(read_attempts(home))
    if "fetch" not in plan.values():
        return reused(plan), False
    with machine_lock(home, LOCK_NAME) as held:
        if held is False:
            return {}, True
        attempts = read_attempts(home)
        plan = decide(attempts)
        results = reused(plan)
        for item in items:
            if plan[item] == "fetch":
                results[item] = refresh_item(home, item, timeout)
                record_attempt(home, attempts, item, results[item][0])
    return results, False


def plan_removed(local, vendor):
    """True when models.local.json plans.<vendor> is "none" (case and surrounding spaces ignored, as the router reads it)."""
    named = (local.get("plans") or {}).get(vendor)
    return isinstance(named, str) and named.strip().lower() == "none"


def vendor_status(vendor, models, local, home, results, busy):
    """-> (cli status dict, cache entry or None, listing for this project or None). Reads the cache (or this run's fetch)."""
    if plan_removed(local, vendor):
        return {"status": "skipped"}, None, None
    if vendor not in LISTERS:
        return {"status": "unlisted"}, None, None
    if vendor in results:
        status, entry = results[vendor]
        if status["status"] != "ok":
            return status, None, None
    else:
        entry = read_cache(home, vendor)
        if entry is None:
            return {"status": "error", "detail": "no cache (refresh lock busy)" if busy else "no cache"}, None, None
        status = {"status": "ok"}
        if entry.get("version"):
            status["version"] = entry["version"]
    try:
        listing = listing_for(vendor, entry["listing"], models)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"status": "error", "detail": ("%s: %s" % (type(exc).__name__, exc))[:200]}, None, None
    return status, entry, listing


def refresh_vendors(models, local):
    return [v for v in sorted(models["vendors"]) if v in LISTERS and not plan_removed(local, v)]


def write_available(cdir, timeout, home, force, since):
    """--write-available: 0 written (or nothing to write), 2 config error."""
    try:
        models, local = load_config(cdir)
    except (OSError, ValueError) as exc:
        warn(exc)
        return 2
    vendors = refresh_vendors(models, local)
    results, busy = refresh_caches(home, vendors, timeout, force, since)
    got = {}
    for vendor in sorted(models["vendors"]):
        status, entry, listing = vendor_status(vendor, models, local, home, results, busy)
        print("%s: %s" % (vendor, status["status"]))
        if listing:
            got[vendor] = {"checked": entry["fetched"][:10], "ids": listing["ids"]}
    print(cache_line(home, vendors))
    return store_available(cdir, got)


def registered_cli_ids(vendor, models):
    """The ids a vendor CLI lists for this project's models of that vendor in models.json: every registered model
    (stand-ins with fallback_only included) at each of its efforts, and the vendor's built-in orchestrator ids."""
    arg = models["vendors"][vendor]["model_arg"]
    ids = {arg.format(model=cli_id(mid, m), effort=e) for mid, m in models["models"].items()
           if m.get("vendor") == vendor for e in efforts_of(m)}
    return ids | {oid for oid, o in (models.get("orchestrators") or {}).items() if o.get("vendor") == vendor}


def unattended_available(got, models):
    """-> (lists safe to write without a human, {vendor: reason} held back). A list is written unattended only when it
    names at least one id models.json knows for that vendor. Anything else (a header or a sign-in line read as a list)
    is held, whatever the previous list was: the previous ids and `checked` stay, and with no previous list there is
    still none, so the router keeps treating the vendor as unknown."""
    safe, held = {}, {}
    for vendor, entry in got.items():
        if set(entry["ids"]) & registered_cli_ids(vendor, models):
            safe[vendor] = entry
        else:
            held[vendor] = "the new list names no model registered for %s; nothing written" % vendor
    return safe, held


def store_available(cdir, got):
    """Write {vendor: {"checked", "ids"}} into models.local.json `available`, leaving every other key and vendor as it is.
    -> 0 written (or nothing to write), 2 models.local.json unreadable or unwritable (file untouched)."""
    if not got:
        return 0
    path = os.path.join(cdir, "models.local.json")
    try:  # reload: keep edits made while the CLIs were answering
        local = load(path, False)
    except (OSError, ValueError) as exc:
        warn("models.local.json changed and is unreadable: %s" % exc)
        return 2
    if not isinstance(local.get("available"), dict):
        local["available"] = {}
    local["available"].update(got)
    try:
        write_json(path, local)
    except OSError as exc:
        warn("models.local.json not written: %s" % exc)
        return 2
    print("wrote available for %s to models.local.json" % ", ".join(sorted(got)))
    return 0


def norm_path(path):
    return os.path.normcase(os.path.abspath(path))


def read_projects(home):
    """The registered projects: a list of entries, or None when projects.json cannot be read."""
    path = os.path.join(home, "projects.json")
    if not os.path.exists(path):
        return []
    try:
        data = load(path, True)
    except (OSError, ValueError):
        return None
    projects = data.get("projects")
    if not isinstance(projects, list):
        return None
    return [p for p in projects if isinstance(p, dict) and isinstance(p.get("path"), str)]


def save_project_results(home, last, removed):
    """Write each project's last result and drop the removed ones. projects.json is read again under registry.lock,
    the lock the installer holds while it adds or removes a project, so no change of either side is lost."""
    path = os.path.join(home, "projects.json")
    with machine_lock(home, REGISTRY_LOCK) as held:
        if held is False:
            warn("projects.json not updated: %s is held by another process" % REGISTRY_LOCK)
            return False
        try:
            data = load(path, True)
            projects = data["projects"]
            if not isinstance(projects, list):
                raise ValueError("projects is not a list")
        except (OSError, ValueError, KeyError) as exc:
            warn("projects.json not updated: %s" % exc)
            return False
        kept = []
        for entry in projects:
            key = norm_path(entry["path"]) if isinstance(entry, dict) and isinstance(entry.get("path"), str) else None
            if key in removed:
                continue
            if key in last:
                entry = dict(entry, last=last[key])
            kept.append(entry)
        try:
            write_json(path, dict(data, projects=kept))
        except OSError as exc:
            warn("projects.json not updated: %s" % exc)
            return False
    return True


def weekly_log(home, text):
    text = scrub(text)
    try:
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "weekly.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (iso(datetime.now(timezone.utc)), text))
    except OSError:
        pass


def run_project(proj, script, home, refreshed=()):
    """Update availability without running collectors that can still use AA caches."""
    env = child_env(TAGTEAM_HOME=home, **{WRITE_AVAILABLE_VAR: " ".join(sorted(refreshed))})
    try:
        version = SCHEMA_LINE.search(Path(script).read_text(encoding="utf-8", errors="replace"))
        if version is None or int(version.group(1)) < COLLECTOR_SCHEMA:
            env.update(TAGTEAM_CONFIG_DIR=os.path.dirname(script), **{LEGACY_PROJECT_VAR: "1"})
            script = os.path.abspath(__file__)
        code, out, err = run_cli([sys.executable, script, "--from-cache", "--project", proj], PROJECT_TIMEOUT,
                                 cwd=proj, env=env)
    except subprocess.TimeoutExpired:
        return -1, "timeout after %ss" % PROJECT_TIMEOUT
    except OSError as exc:
        return -1, ("%s: %s" % (type(exc).__name__, exc))[:200]
    lines = [x for x in (out.strip().splitlines() or err.strip().splitlines()) if x.strip()]
    return code, scrub(re.sub(r"^exit=-?\d+ ", "", lines[-1] if lines else "")[:200])


def daily(args, home, since, name="daily"):
    """Refresh CLI listings and write availability for the vendors that succeeded."""
    items = sorted(LISTERS)
    results, busy = refresh_caches(home, items, args.timeout, True, since)
    outcome = {item: results[item][0]["status"] if item in results else ("error" if busy else "ok") for item in items}
    failed = [item for item in items if outcome[item] != "ok"]
    refreshed = [item for item in items if outcome[item] == "ok"]
    statuses = " ".join("%s=%s" % (item, outcome[item]) for item in items)
    why = "".join("; %s: %s" % (item, results[item][0]["detail"])
                  for item in items if item in results and results[item][0].get("detail"))
    weekly_log(home, "refresh %s%s%s" % (statuses, " (refresh lock busy)" if busy else "", why))
    code = 3 if len(failed) == len(items) else (1 if failed else 0)
    projects = read_projects(home)
    last, removed, project_failed = {}, set(), 0
    if projects is None:
        weekly_log(home, "projects.json unreadable: no project processed")
        warn("projects.json is unreadable; no project processed")
        code = max(code, 1)
        projects = []
    for entry in projects:
        proj = entry["path"]
        script = os.path.join(proj, ".claude", "tagteam", "models_collect.py")
        reason = "folder missing" if not os.path.isdir(proj) else (
            "collector missing" if not os.path.isfile(script) else None)
        if reason:
            removed.add(norm_path(proj))
            weekly_log(home, "project %s removed from the list: %s" % (proj, reason))
            continue
        result, note = run_project(proj, script, home, refreshed)
        last[norm_path(proj)] = {"at": iso(datetime.now(timezone.utc)), "exit": result}
        if result != 0:
            project_failed += 1
            code = max(code, 1)
        weekly_log(home, "project %s exit=%d %s" % (proj, result, note))
    if (last or removed) and not save_project_results(home, last, removed):
        code = max(code, 1)
    summary = "%s: exit=%d refresh %s projects=%d failed=%d removed=%d" % (
        name, code, statuses, len(last), project_failed, len(removed))
    if not stdout_is(os.path.join(home, "weekly.log")):  # launchd and cron send stdout to weekly.log already
        weekly_log(home, summary)  # the Windows task keeps no stdout at all
    print(summary)
    return code


def stdout_is(path):
    """True when our stdout is that very file: a regular file with the same device and inode (a Windows pipe or console
    can report 0 for both, so only a regular file counts)."""
    try:
        out, there = os.fstat(sys.stdout.fileno()), os.stat(path)
        return stat.S_ISREG(out.st_mode) and out.st_ino != 0 and os.path.samestat(out, there)
    except (OSError, ValueError, AttributeError):  # no stdout, a stream without a descriptor, or no log yet
        return False


def main(argv):
    ap = argparse.ArgumentParser(description="Collect vendor model lists into a proposal file.")
    ap.add_argument("--project")
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--refresh", action="store_true", help="fetch again even when the cache is fresh")
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--mark-applied", action="store_true")
    modes.add_argument("--write-bench", action="store_true")
    modes.add_argument("--write-available", action="store_true")
    modes.add_argument("--from-cache", action="store_true", help="write the proposal from the cache, no network")
    modes.add_argument("--daily", action="store_true",
                       help="refresh the machine-wide CLI lists and project availability")
    modes.add_argument("--weekly", action="store_true", help="the same as --daily (tasks registered before --daily)")
    args = ap.parse_args(argv)
    if args.refresh and args.from_cache:
        ap.error("--refresh cannot be combined with --from-cache")
    since = time.time()
    home = tagteam_home()
    if args.daily or args.weekly:
        return daily(args, home, since, "daily" if args.daily else "weekly")
    here = os.path.dirname(os.path.abspath(__file__))
    cdir = os.environ.get("TAGTEAM_CONFIG_DIR") or here
    if args.write_bench:
        print("--write-bench was retired. From the project root, run python .claude/tagteam/update_models_from_aa.py for an explicit AA update.")
        return 0
    if args.write_available:
        return write_available(cdir, args.timeout, home, args.refresh, since)
    project = os.path.abspath(args.project or os.path.dirname(os.path.dirname(here)))
    state = statelib.state_dir(project)
    try:
        statelib.ensure_writable(state)
    except statelib.StateError as exc:
        warn(exc)
        return 2
    proposal = os.path.join(state, "model-update.json")
    if args.mark_applied:
        try:
            current = load(proposal, True)
        except (OSError, ValueError) as exc:
            warn("no proposal to mark: %s" % exc)
            return 2
        write_json(os.path.join(state, "model-update.applied"), {
            "digest": current.get("digest"), "applied_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
        print("marked applied: %s" % current.get("digest"))
        return 0
    try:
        models, local = load_config(cdir)
    except (OSError, ValueError) as exc:
        warn(exc)
        log(state, "config error: %s" % exc)
        return 2
    vendors = refresh_vendors(models, local)
    results, busy = ({}, False) if args.from_cache else refresh_caches(
        home, vendors, args.timeout, args.refresh, since)
    cli, avail, changes = {}, {}, []
    for vendor in sorted(models["vendors"]):
        cli[vendor], entry, listing = vendor_status(vendor, models, local, home, results, busy)
        if listing:
            avail[vendor] = {"checked": entry["fetched"][:10], "ids": listing["ids"]}
            changes += compare(vendor, listing, models, local)
    changes = [c for c in changes if c["kind"] not in AVAILABILITY_KINDS]  # written by the daily job, never proposed
    changes.sort(key=lambda c: (c["kind"], c["vendor"], c.get("model") or c.get("id") or c.get("grade") or "",
                                c.get("metric") or "", c.get("effort") or ""))
    legacy_project = args.from_cache and os.environ.get(LEGACY_PROJECT_VAR) == "1"
    diagnostics_failed = False
    if not legacy_project:
        try:
            write_diagnostics(proposal, {"schema": 2, "created": iso(), "project": project.replace("\\", "/"),
                                         "cli": cli, "available": avail, "changes": changes,
                                         "digest": digest(changes, cli)})
        except OSError as exc:
            warn("could not preserve or write model-list diagnostics: %s" % exc)
            diagnostics_failed = True
    targets = [v for v, c in cli.items() if c["status"] in ("ok", "error", "missing")]
    failed = [v for v in targets if cli[v]["status"] != "ok"]
    code = 3 if targets and len(failed) == len(targets) else (1 if failed or diagnostics_failed else 0)
    if args.from_cache and WRITE_AVAILABLE_VAR in os.environ:  # the daily job: the vendors it refreshed just now
        named = set(os.environ[WRITE_AVAILABLE_VAR].split())
        safe, held = unattended_available({v: a for v, a in avail.items() if v in named}, models)
        for vendor, why in sorted(held.items()):
            warn("available.%s not written: %s" % (vendor, why))
            log(state, "available.%s not written: %s" % (vendor, why))
        if store_available(cdir, safe) != 0 or held:
            code = max(code, 1)
    summary = "exit=%d %s changes=%d%s" % (
        code, " ".join("%s=%s" % (v, c["status"]) for v, c in cli.items()), len(changes),
        " (project collector needs updating)" if legacy_project else "")
    log(state, summary)
    print(cache_line(home, vendors))
    print(summary)
    return code


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main(sys.argv[1:]))
