#!/usr/bin/env python3
"""
fwcheck2 release scanner.

For every tracked CSC/model pair the Samsung FOTA server publishes
version.xml with the latest public firmware. It is written to
current.<CSC>.<MODEL> and committed; the GitHub push webhook makes the
Telegram bot post it.

Efficiency / robustness:
  * network: thread pool, keep-alive sessions, retries with backoff,
    conditional requests (ETag / If-Modified-Since): an unchanged pair costs
    one tiny 304 request
  * git: only the main thread touches git (no index.lock races), files left
    uncommitted by crashed runs are reset on the next start, pushes go in
    chunks of <= 20 commits (GitHub's webhook lists at most 20 per push)
  * the same build on many CSCs becomes one commit (= one Telegram line)
  * a lock file prevents overlapping runs, the whole run is niced
  * --update adds new CSC/model pairs seen on SamFW to valid_combinations.json
  * EOL: pairs without a build for EOL_MONTHS live in
    valid_combinations.eol.json and are only checked by the monthly --eol run,
    which also re-sorts both lists. Their current.* files stay where they are.
"""
import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parent
COMBO_FILE = ROOT / "valid_combinations.json"
EOL_FILE = ROOT / "valid_combinations.eol.json"
EOL_MONTHS = 12  # no new build for this long -> EOL list
CACHE_FILE = ROOT / ".latest_cache.json"
LOCK_FILE = ROOT / ".latest.lock"
LOG_FILE = Path.home() / "fw_python.log"
BASE_URL = "http://fota-cloud-dn.ospserver.net/firmware"
GIT_REMOTE = "origin"
GIT_BRANCH = "main"
PUSH_CHUNK = 20  # GitHub push webhooks list at most 20 commits
NET_THREADS = 48

# SamFW: newest uploads, 100 per page
SAMFW_URL = "https://samfrew.com/firmware/upload/Desc/{offset}/100"
SAMFW_PAGES = 10
SAMFW_MIN_ANDROID = 13
SAMFW_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; CSCUpdater/1.0)"}
SAMFW_ROW_RE = re.compile(r'_tableRow"[^>]*>(.*?)</a>', re.S)
SAMFW_MODEL_RE = re.compile(r'_modelValue">\s*(SM-[A-Z0-9]+)\s*<')
SAMFW_REGION_RE = re.compile(r'_regionCode">\s*([A-Z0-9]{3})\s*<')
SAMFW_ANDROID_RE = re.compile(r"Android\s+(\d+)")

LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
MONTHS = "ABCDEFGHIJKL"
CURRENT_RE = re.compile(r"current\.[A-Z0-9]+\.SM-[A-Z0-9]+$")

_logbuf: List[str] = []


def log(msg: str, keep: bool = True) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, file=sys.stderr, flush=True)
    if keep:
        _logbuf.append(line)


# ---------------------------------------------------------------- HTTP
_tls = threading.local()


def session() -> requests.Session:
    s = getattr(_tls, "s", None)
    if s is None:
        s = requests.Session()
        retry = Retry(total=3, backoff_factor=1.5, status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=("GET",), respect_retry_after_header=True)
        adapter = HTTPAdapter(max_retries=retry, pool_connections=2, pool_maxsize=2)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        _tls.s = s
    return s


# ---------------------------------------------------------------- state
def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json_atomic(path: Path, data, indent=None) -> None:
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=indent, ensure_ascii=False) + ("\n" if indent else ""), encoding="utf-8")
    tmp.replace(path)


def load_pairs(combos: dict) -> List[Tuple[str, str]]:
    pairs = []
    for csc, models in combos.get("CSC", {}).items():
        if isinstance(models, dict):
            pairs += [(csc, m) for m, ok in models.items() if ok]
    return pairs


def load_combos(path: Path, required: bool) -> dict:
    d = load_json(path, None)
    if not isinstance(d, dict) or not isinstance(d.get("CSC"), dict):
        if required:
            log(f"[-] Cannot read {path}")
            sys.exit(1)
        d = {"CSC": {}}
    return d


def has(combos: dict, csc: str, model: str) -> bool:
    return bool(combos["CSC"].get(csc, {}).get(model))


def move(src: dict, dst: dict, csc: str, model: str) -> None:
    src["CSC"].get(csc, {}).pop(model, None)
    if csc in src["CSC"] and not src["CSC"][csc]:
        del src["CSC"][csc]
    dst["CSC"].setdefault(csc, {})[model] = True


def build_age(csc: str, model: str) -> Optional[int]:
    """Months since the build in current.<csc>.<model>; None = no (parsable) firmware."""
    try:
        fw = (ROOT / f"current.{csc}.{model}").read_text().split("\n", 1)[0]
    except OSError:
        return None
    tail = fw.split("/")[0][-5:]
    if len(tail) != 5 or tail[2] not in LETTERS or tail[3] not in MONTHS:
        return None
    now = datetime.now()
    dy = (LETTERS.index(tail[2]) - (now.year - 2001) % 26 + 13) % 26 - 13  # signed years from now
    return now.year * 12 + now.month - 1 - ((now.year + dy) * 12 + MONTHS.index(tail[3]))


def resort(combos: dict, eol: dict, skip: set) -> Tuple[int, int]:
    """Stale active pairs -> EOL, pairs with a recent build -> active. Pairs without
    firmware stay where they are (an unreleased device's first release is news)."""
    to_eol = back = 0
    for csc, model in load_pairs(combos):
        age = build_age(csc, model)
        if f"{csc}/{model}" not in skip and age is not None and age >= EOL_MONTHS:
            move(combos, eol, csc, model)
            to_eol += 1
    for csc, model in load_pairs(eol):
        age = build_age(csc, model)
        if age is not None and age < EOL_MONTHS:
            move(eol, combos, csc, model)
            back += 1
    return to_eol, back


# ---------------------------------------------------------------- git
def git(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def git_sync() -> None:
    r = git("pull", "--rebase", "--autostash", "-q", GIT_REMOTE, GIT_BRANCH)
    if r.returncode:
        log(f"[!] git pull failed (continuing): {r.stderr.strip()[:300]}")


def commit(paths: List[str], msg: str) -> bool:
    git("add", "--", *paths)
    r = git("commit", "-q", "-m", msg, "--", *paths)
    if r.returncode:
        log(f"[!] commit failed for {msg!r}: {(r.stderr or r.stdout).strip()[:300]}")
        return False
    return True


def recover_dirty() -> int:
    """Reset current.* files left uncommitted by crashed runs; the scan
    re-detects whatever is still different."""
    r = git("status", "--porcelain", "--untracked-files=all", "--", "current.*")
    tracked, untracked = [], []
    for line in r.stdout.splitlines():
        path = line[3:].strip()
        if CURRENT_RE.match(path):
            (untracked if line.startswith("??") else tracked).append(path)
    if tracked:
        git("checkout", "--", *tracked)
    for path in untracked:
        (ROOT / path).unlink(missing_ok=True)
    return len(tracked) + len(untracked)


def push_in_chunks(n_new: int) -> None:
    """Push the last n_new commits so that no push carries more than PUSH_CHUNK commits."""
    if n_new <= 0:
        return
    shas = git("rev-list", "--reverse", f"-{n_new}", "HEAD").stdout.split()
    points = shas[PUSH_CHUNK - 1::PUSH_CHUNK]
    if not points or points[-1] != shas[-1]:
        points.append(shas[-1])
    for sha in points:
        for attempt in range(3):
            r = git("push", "-q", GIT_REMOTE, f"{sha}:refs/heads/{GIT_BRANCH}")
            if r.returncode == 0:
                break
            log(f"[!] push failed (try {attempt + 1}): {r.stderr.strip()[:300]}")
            time.sleep(5 * (attempt + 1))
        else:
            return
        time.sleep(2)  # let the bot handle one webhook at a time


# ---------------------------------------------------------------- SamFW
def samfw_page(offset: int) -> List[Tuple[str, str]]:
    r = session().get(SAMFW_URL.format(offset=offset), headers=SAMFW_HEADERS, timeout=25)
    r.raise_for_status()
    out = []
    for row in SAMFW_ROW_RE.findall(r.text):
        m, c, a = SAMFW_MODEL_RE.search(row), SAMFW_REGION_RE.search(row), SAMFW_ANDROID_RE.search(row)
        if m and c and a and int(a.group(1)) >= SAMFW_MIN_ANDROID:
            out.append((c.group(1), m.group(1)))
    return out


def update_from_samfw(combos: dict, eol: dict) -> Tuple[List[str], int]:
    """Add CSC/model pairs from SamFW's newest uploads (new firmware for an EOL pair
    moves it back to the active list). Returns (added pairs, revived count)."""
    seen, rows = set(), 0
    for page in range(SAMFW_PAGES):
        try:
            got = samfw_page(page * 100)
        except requests.RequestException as e:
            log(f"[!] SamFW page {page}: {e}")
            break
        if not got:
            break
        rows += len(got)
        seen.update(got)
        time.sleep(0.3)
    if not rows:
        log("[!] SamFW: no rows parsed - page layout changed?")
        return [], 0
    added, revived = [], 0
    for csc, model in sorted(seen):
        if has(combos, csc, model):
            continue
        if has(eol, csc, model):
            move(eol, combos, csc, model)
            revived += 1
        else:
            combos["CSC"].setdefault(csc, {})[model] = True
            added.append(f"{csc}/{model}")
    log(f"[+] SamFW: {rows} rows, {len(added)} new pair(s), {revived} back from EOL")
    return added, revived


# ---------------------------------------------------------------- scanning
def fetch_pair(csc: str, model: str, entry: dict):
    """-> (status, payload). status: unchanged | ok | gone | invalid"""
    hdr = {"User-Agent": f"samsung {model} SyncML DM Client"}
    if entry.get("etag"):
        hdr["If-None-Match"] = entry["etag"]
    if entry.get("lm"):
        hdr["If-Modified-Since"] = entry["lm"]
    r = session().get(f"{BASE_URL}/{csc}/{model}/version.xml", headers=hdr, timeout=25)
    if r.status_code == 304:
        return "unchanged", None
    if r.status_code in (403, 404):
        return "gone", None
    r.raise_for_status()
    validators = {k: v for k, v in (("etag", r.headers.get("ETag")), ("lm", r.headers.get("Last-Modified"))) if v}
    try:
        root = ET.fromstring(r.text)
    except ET.ParseError:
        return "invalid", None
    node = root.find(".//latest")
    latest = root.findtext(".//latest")
    android = node.attrib.get("o") if node is not None else None
    if not latest or "/" not in latest:
        return "invalid", validators
    return "ok", (validators, latest, android)


def main() -> None:
    ap = argparse.ArgumentParser(description="Samsung FOTA release scanner")
    ap.add_argument("--update", action="store_true", help="add new CSC/model pairs from SamFW first")
    ap.add_argument("--eol", action="store_true", help="scan the EOL list instead and re-sort both lists (monthly)")
    ap.add_argument("--only-model", help="only this model, e.g. S908B or SM-S908B")
    ap.add_argument("--only-csc", help="only this CSC, e.g. EUX")
    ap.add_argument("--no-push", action="store_true", help="commit but do not push")
    ap.add_argument("--force", action="store_true", help="ignore the 304 cache")
    ap.add_argument("--dry-run", action="store_true", help="no file writes, no git")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    os.chdir(ROOT)
    try:
        os.nice(10)
    except OSError:
        pass

    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("[-] Another run is active, exiting", keep=False)
        return

    start = time.time()
    commits = 0
    if not args.dry_run:
        git_sync()
        n = recover_dirty()
        if n:
            log(f"[+] Reset {n} uncommitted file(s) from earlier runs")

    combos = load_combos(COMBO_FILE, required=True)
    eol = load_combos(EOL_FILE, required=False)
    cache = {} if args.force else load_json(CACHE_FILE, {})

    added, revived = update_from_samfw(combos, eol) if args.update else ([], 0)

    pairs = load_pairs(eol if args.eol else combos)
    if args.only_csc:
        pairs = [p for p in pairs if p[0] == args.only_csc.upper()]
    if args.only_model:
        want = args.only_model.upper()
        want = want if want.startswith("SM-") else "SM-" + want
        pairs = [p for p in pairs if p[1] == want]
    if not pairs and not args.eol:
        log("[-] No CSC/model pairs to process")
        sys.exit(1)

    stats = {"unchanged": 0, "ok": 0, "gone": 0, "invalid": 0, "error": 0}
    changes = []  # (csc, model, latest, android, file content, validators)
    with ThreadPoolExecutor(NET_THREADS) as net:
        futs = {net.submit(fetch_pair, c, m, cache.get(f"{c}/{m}", {})): (c, m) for c, m in pairs}
        for fut in as_completed(futs):
            c, m = futs[fut]
            try:
                status, payload = fut.result()
            except Exception as e:
                stats["error"] += 1
                if args.verbose:
                    log(f"[!] {c}/{m}: {type(e).__name__}: {str(e)[:160]}", keep=False)
                continue
            stats[status] += 1
            if status == "invalid" and payload:
                cache[f"{c}/{m}"] = payload
            if status != "ok":
                continue
            validators, latest, android = payload
            content = f"{latest}\n" + (f"ANDROID_VERSION={android}\n" if android else "")
            path = ROOT / f"current.{c}.{m}"
            old = path.read_text() if path.is_file() else None
            if old != content:  # validators are cached once the commit went through
                changes.append((c, m, latest, android, content, validators))
            else:
                cache[f"{c}/{m}"] = validators

    def write(items) -> List[str]:
        paths = []
        for c, m, _, _, content, _ in items:
            path = ROOT / f"current.{c}.{m}"
            tmp = path.with_name("." + path.name + ".tmp")
            tmp.write_text(content)
            tmp.replace(path)
            paths.append(path.name)
        return paths

    # --- pairs new from SamFW: combos file + their current firmware in one quiet
    # commit (no ':' in the first line -> the bot does not post it)
    new_set = set(added)
    seed = [it for it in changes if f"{it[0]}/{it[1]}" in new_set]
    changes = [it for it in changes if f"{it[0]}/{it[1]}" not in new_set]
    if added or revived:
        log(f"[+] Tracking {len(added)} new pair(s), {len(seed)} with firmware, {revived} back from EOL")
        if not args.dry_run:
            save_json_atomic(COMBO_FILE, combos, indent=2)
            save_json_atomic(EOL_FILE, eol, indent=2)
            msg = f"Tracking {len(added)} more CSC/model pair(s), {revived} back from EOL\n\n" + "\n".join(added)
            if commit([COMBO_FILE.name, EOL_FILE.name] + write(seed), msg):
                commits += 1
                for c, m, *_, validators in seed:
                    cache[f"{c}/{m}"] = validators

    # --- write + commit (main thread only). The same build usually shows up on many
    # CSCs at once: one commit (= one Telegram line) per model + PDA.
    groups: Dict[Tuple[str, str, Optional[str]], list] = {}
    for item in sorted(changes, key=lambda x: (x[0], x[1])):
        c, m, latest, android = item[:4]
        log(f"[+] NEW {c}/{m}: {latest}" + (f" (Android {android})" if android else ""))
        groups.setdefault((m, latest.split("/")[0], android), []).append(item)
    for (m, pda, android), items in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        label = f" (Android {android})" if android else ""
        if len(items) == 1:
            c, _, latest = items[0][:3]
            msg = f"{c}/{m}: {latest}{label}"
        else:
            cs = [it[0] for it in items]
            where = ", ".join(cs[:10]) + (f" +{len(cs) - 10}" if len(cs) > 10 else "")
            msg = f"{m}: {pda}{label} on {len(cs)} CSCs ({where})"
        if args.dry_run:
            log(f"    commit: {msg}", keep=False)
            continue
        if commit(write(items), msg):
            commits += 1
            for c, _, _, _, _, validators in items:
                cache[f"{c}/{m}"] = validators

    # --- monthly: re-sort active/EOL by the age of the committed builds
    if args.eol and not args.only_model and not args.only_csc:
        skip = set(added) | ({f"{c}/{m}" for c, m, *_ in changes} if args.dry_run else set())
        to_eol, back = resort(combos, eol, skip)
        log(f"[+] EOL re-sort: {to_eol} pair(s) to EOL, {back} back to active "
            f"({len(load_pairs(combos))} active, {len(load_pairs(eol))} EOL)")
        if (to_eol or back) and not args.dry_run:
            save_json_atomic(COMBO_FILE, combos, indent=2)
            save_json_atomic(EOL_FILE, eol, indent=2)
            # no ':' in the first line -> the bot does not post it
            if commit([COMBO_FILE.name, EOL_FILE.name],
                      f"EOL list - {to_eol} pair(s) moved there, {back} back to active"):
                commits += 1

    if not args.dry_run:
        save_json_atomic(CACHE_FILE, cache)
        if not args.no_push:
            push_in_chunks(commits)

    log(f"[+] Done in {time.time() - start:.0f}s: {stats}, changed: {len(changes)}, commits: {commits}")
    if not args.dry_run:
        with open(LOG_FILE, "a") as f:
            f.write("\n".join(_logbuf) + "\n")


if __name__ == "__main__":
    main()
