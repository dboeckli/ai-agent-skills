#!/usr/bin/env python3
"""Propose a load-balanced, cadence-aware GitHub Actions cron schedule.

Collects scheduled workflows (via `gh` or local checkouts), classifies them by
weighted load (Docker pulls, integration tests, GitHub cache, measured runner
load), prefers GitHub off-peak capacity windows and spreads daily schedules
across a configurable cadence (every 1..31 days). Read-only: it never edits
workflows and only writes a Markdown proposal report.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import datetime
import json
import math
import random
import re
import statistics
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

WEIGHTS = {"pulls": 0.30, "it": 0.30, "cache": 0.20, "runner": 0.20}
CATEGORY_A = 55.0
CATEGORY_B = 35.0
CATEGORY_FACTOR = {"A": 1.3, "B": 1.0, "C": 0.8}
MINUTE_SLOTS = 60
DEADLINE = 120


def avail(hour: int) -> int:
    """Return GitHub capacity availability for a UTC hour: 2=off-peak, 1=transition, 0=peak."""
    if hour in (22, 23, 0, 1, 2, 3, 4, 5, 6):
        return 2
    if 7 <= hour <= 12:
        return 1
    return 0


def avail_label(hour: int) -> str:
    return {2: "Off-Peak", 1: "Übergang", 0: "Peak"}[avail(hour)]


def parse_cadence(value: str) -> int:
    raw = value.strip().lower()
    if raw in ("daily", "1", "1d"):
        return 1
    match = re.fullmatch(r"(?:every[-_]?)?(\d+)d?", raw)
    if not match:
        raise argparse.ArgumentTypeError("cadence must be 'daily' or an integer number of days (1..31)")
    days = int(match.group(1))
    if not 1 <= days <= 31:
        raise argparse.ArgumentTypeError("cadence must be between 1 and 31 days")
    return days


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", help="GitHub owner to scan (default: authenticated gh user)")
    parser.add_argument("--repo", action="append", default=[], help="explicit owner/repo (repeatable)")
    parser.add_argument("--local", help="scan local checkouts under this directory instead of GitHub API")
    parser.add_argument("--cadence", type=parse_cadence, default=1, help="target cadence for daily schedules in days (default: 1)")
    parser.add_argument("--tz", default="Europe/Zurich", help="local timezone for display (default: Europe/Zurich)")
    parser.add_argument("--limit", type=int, default=200, help="max repositories for owner scan (default: 200)")
    parser.add_argument("--out", default="target/cron-schedule-proposal.md", help="Markdown report path")
    parser.add_argument("--no-report", action="store_true", help="print summary only, do not write the report")
    parser.add_argument("--no-jobs", action="store_true", help="skip Jobs API measurements (runner load = fallback)")
    return parser.parse_args()


def gh(args: list[str]) -> str | None:
    try:
        return subprocess.check_output(["gh", *args], text=True, stderr=subprocess.DEVNULL, timeout=DEADLINE)
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        return None


def gh_json(args: list[str]):
    out = gh(args)
    if not out or not out.strip():
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def default_owner() -> str | None:
    data = gh_json(["api", "user"])
    return data.get("login") if isinstance(data, dict) else None


def discover_repos(args: argparse.Namespace) -> list[dict]:
    """Return repositories with workflow files: [{repo, display, branch, workflows: {name: content}}]."""
    repos: list[dict] = []
    if args.local:
        root = Path(args.local).expanduser()
        if not root.is_dir():
            sys.exit(f"Directory not found: {root}")
        for repo_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            wf_dir = repo_dir / ".github" / "workflows"
            if not wf_dir.is_dir():
                continue
            workflows = {}
            for wf in sorted(wf_dir.iterdir()):
                if wf.is_file() and wf.suffix in (".yml", ".yaml"):
                    workflows[wf.name] = wf.read_text(encoding="utf-8", errors="replace")
            if not workflows:
                continue
            slug = local_slug(repo_dir)
            branch = local_branch(repo_dir)
            repos.append({"repo": slug, "display": slug or repo_dir.name, "branch": branch, "workflows": workflows})
        return repos

    explicit = args.repo or []
    owner = args.owner or (None if explicit else default_owner())
    repo_branches: list[tuple[str, str]] = []
    if explicit:
        for slug in explicit:
            info = gh_json(["api", f"repos/{slug}"])
            branch = ((info or {}).get("default_branch")) or "master"
            repo_branches.append((slug, branch))
    else:
        if not owner:
            sys.exit("Could not determine GitHub owner; pass --owner or --repo")
        listed = gh_json(["repo", "list", owner, "--limit", str(args.limit), "--json", "nameWithOwner,defaultBranchRef"]) or []
        for item in listed:
            branch = ((item.get("defaultBranchRef") or {}).get("name")) or "master"
            repo_branches.append((item["nameWithOwner"], branch))

    def fetch_repo(pair: tuple[str, str]):
        slug, branch = pair
        listing = gh_json(["api", f"repos/{slug}/contents/.github/workflows?ref={branch}"])
        if not isinstance(listing, list):
            return None
        workflows = {}
        for entry in listing:
            name = entry.get("name", "")
            if entry.get("type") != "file" or not name.endswith((".yml", ".yaml")):
                continue
            content = get_file(slug, branch, f".github/workflows/{name}")
            if content is not None:
                workflows[name] = content
        if not workflows:
            return None
        return {"repo": slug, "display": slug, "branch": branch, "workflows": workflows}

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        for result in pool.map(fetch_repo, repo_branches):
            if result:
                repos.append(result)
    return repos


def local_slug(repo_dir: Path) -> str | None:
    try:
        url = subprocess.check_output(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    match = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", url)
    return f"{match.group(1)}/{match.group(2)}" if match else None


def local_branch(repo_dir: Path) -> str:
    try:
        ref = subprocess.check_output(
            ["git", "-C", str(repo_dir), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return ref.split("/")[-1] or "master"
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "master"


def get_file(repo: str, branch: str, path: str) -> str | None:
    data = gh_json(["api", f"repos/{repo}/contents/{path}?ref={branch}"])
    if not isinstance(data, dict):
        return None
    if data.get("content"):
        try:
            return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        except Exception:
            return None
    return None


def extract_crons(content: str) -> list[str]:
    crons: list[str] = []
    for line in content.splitlines():
        stripped = line.split("#", 1)[0]
        match = re.match(r"^\s*-?\s*cron:\s*(.+?)\s*$", stripped)
        if not match:
            continue
        value = match.group(1).strip().strip("'\"")
        if value:
            crons.append(value)
    return crons


def cron_frequency(parts: list[str]) -> str:
    if len(parts) != 5:
        return "custom"
    dom, mon, dow = parts[2], parts[3], parts[4]
    if dom == "*" and mon == "*" and dow == "*":
        return "daily"
    if mon == "*" and dow != "*":
        return "weekly"
    return "custom"


def repo_metadata(repo: str | None, branch: str) -> dict:
    defaults = {
        "subcharts": 0,
        "it_files": 0,
        "compose_files": [],
        "compose_images": 0,
        "testcontainers": False,
        "oci_deps": 0,
        "cache_mb": 0.0,
        "is_maven": False,
        "has_deploy": False,
    }
    if not repo or "/" not in repo:
        return defaults
    out = dict(defaults)
    tree = gh_json(["api", f"repos/{repo}/git/trees/{branch}?recursive=1"])
    paths = [t["path"] for t in (tree or {}).get("tree", []) if t.get("type") == "blob"]
    out["is_maven"] = "pom.xml" in paths
    out["subcharts"] = len({p.split("/")[2] for p in paths if re.match(r"helm-charts/charts/[^/]+/Chart\.yaml$", p)})
    out["it_files"] = sum(1 for p in paths if re.search(r"(IntegrationTest|IT)\.java$", p))
    compose_paths = [p for p in paths if re.search(r"(^|/)docker-compose.*\.ya?ml$|(^|/)compose\.ya?ml$", p, re.I)]
    out["compose_files"] = compose_paths
    out["has_deploy"] = ".github/workflows/deploy-and-test-cluster.yml" in paths
    images = set()
    for path in compose_paths:
        content = get_file(repo, branch, path) or ""
        images.update(re.findall(r"^\s*image:\s*['\"]?([^\s'\"]+)", content, re.M))
    out["compose_images"] = len(images)
    pom = get_file(repo, branch, "pom.xml") or ""
    out["testcontainers"] = "testcontainers" in pom.lower()
    deps = get_file(repo, branch, "helm-charts/dependencies-Chart.yaml") or ""
    out["oci_deps"] = len(re.findall(r"^\s*repository:\s*[\"']?oci://", deps, re.M))
    caches = gh_json(["api", f"repos/{repo}/actions/caches?per_page=100"]) or {}
    master_ref = f"refs/heads/{branch}"
    maven_sizes = [
        c.get("size_in_bytes", 0)
        for c in caches.get("actions_caches", [])
        if c.get("ref") == master_ref and "maven" in c.get("key", "") and "jdk" not in c.get("key", "")
    ]
    cache_mb = (max(maven_sizes) / 1024 / 1024) if maven_sizes else 0.0
    if cache_mb == 0 and out["is_maven"]:
        cache_mb = 200.0
    out["cache_mb"] = round(cache_mb, 1)
    return out


def parse_dt(value: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


def jobs_of_run(repo: str, run_id: int) -> dict | None:
    data = gh_json(["api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"])
    if not isinstance(data, dict):
        return None
    jobs = [j for j in data.get("jobs", []) if j.get("started_at") and j.get("completed_at")]
    if not jobs:
        return None
    durations = []
    events = []
    for job in jobs:
        start, end = parse_dt(job["started_at"]), parse_dt(job["completed_at"])
        durations.append(max(0.0, (end - start).total_seconds() / 60))
        events.append((start, 1))
        events.append((end, -1))
    events.sort()
    current = peak = 0
    for _, delta in events:
        current += delta
        peak = max(peak, current)
    return {"job_minutes": sum(durations), "peak": peak, "jobs": len(jobs)}


def measure_runs(repo: str | None, workflow: str, event: str | None, take: int = 3) -> dict | None:
    if not repo or "/" not in repo:
        return None
    cmd = ["run", "list", "--repo", repo, "--workflow", workflow, "--limit", "20", "--json", "databaseId,event,status,conclusion"]
    if event:
        cmd += ["--event", event]
    runs = gh_json(cmd) or []
    if event:
        runs = [r for r in runs if r.get("event") == event]
    completed = [r for r in runs if r.get("status") == "completed"]
    successful = [r for r in completed if r.get("conclusion") == "success"]
    chosen = (successful or completed)[:take]
    samples = []
    for run in chosen:
        metrics = jobs_of_run(repo, run["databaseId"])
        if metrics:
            samples.append(metrics)
    if not samples:
        return None
    return {
        "job_minutes": round(statistics.median(s["job_minutes"] for s in samples), 1),
        "peak": int(round(statistics.median(s["peak"] for s in samples))),
        "jobs": int(round(statistics.median(s["jobs"] for s in samples))),
        "samples": len(samples),
    }


def collect_entries(args: argparse.Namespace, repos: list[dict]) -> list[dict]:
    workflow_tasks = []
    for repo_info in repos:
        for wf_name, content in repo_info["workflows"].items():
            if extract_crons(content):
                workflow_tasks.append((repo_info, wf_name, content))

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        meta_futures = {id(ri): pool.submit(repo_metadata, ri["repo"], ri["branch"]) for ri in repos}
        sched_futures = {}
        if not args.no_jobs:
            for ri, wf_name, _ in workflow_tasks:
                sched_futures[(id(ri), wf_name)] = pool.submit(measure_runs, ri["repo"], wf_name, "schedule")
        metas = {key: future.result() for key, future in meta_futures.items()}
        deploy_futures = {}
        if not args.no_jobs:
            for ri, _, content in workflow_tasks:
                key = id(ri)
                if key not in deploy_futures and metas[key]["has_deploy"] and re.search(
                    r"Trigger-Deploy|deploy-and-test-cluster\.yml", content
                ):
                    deploy_futures[key] = pool.submit(
                        measure_runs, ri["repo"], "deploy-and-test-cluster.yml", None
                    )
        deploy_metrics = {key: future.result() for key, future in deploy_futures.items()}
        sched_metrics = {key: future.result() for key, future in sched_futures.items()}

    entries = []
    for repo_info, wf_name, content in workflow_tasks:
        key = id(repo_info)
        meta = metas[key]
        repo_slug = repo_info["repo"]
        display = repo_info["display"]
        triggers_deploy = bool(re.search(r"Trigger-Deploy|deploy-and-test-cluster\.yml", content))
        base_applies = bool(re.search(r"\b(mvn|maven|gradle|helm|deploy)\b", content, re.I))
        sched = sched_metrics.get((key, wf_name))
        deploy = deploy_metrics.get(key) if triggers_deploy else None
        job_minutes = (sched or {}).get("job_minutes", 0.0)
        peak = (sched or {}).get("peak", 1)
        deploy_minutes = (deploy or {}).get("job_minutes", 0.0)
        deploy_peak = (deploy or {}).get("peak", 0)
        total_job_minutes = job_minutes + deploy_minutes
        total_peak = max(peak, deploy_peak)

        pulls = 0.0
        f_it = 0.0
        f_cache = 0.0
        if base_applies:
            deploy_chart = 1 if (triggers_deploy and meta["has_deploy"]) else 0
            pulls = meta["compose_images"] + meta["subcharts"] + meta["oci_deps"] + deploy_chart
            f_it = min(
                10.0,
                (4.0 if meta["testcontainers"] else 0.0)
                + (3.0 if meta["compose_files"] else 0.0)
                + min(3.0, meta["it_files"] / 3.0),
            )
            f_cache = min(10.0, meta["cache_mb"] / 40.0)
        f_pull = min(10.0, pulls * 10.0 / 15.0)
        f_runner = min(10.0, min(8.0, total_job_minutes / 5.0) + min(2.0, total_peak / 6.0))
        score = 10.0 * (
            WEIGHTS["pulls"] * f_pull
            + WEIGHTS["it"] * f_it
            + WEIGHTS["cache"] * f_cache
            + WEIGHTS["runner"] * f_runner
        )
        category = "A" if score >= CATEGORY_A else ("B" if score >= CATEGORY_B else "C")
        note = ""
        if total_peak >= 6 or total_job_minutes >= 40:
            if category != "A":
                note = "A (Matrix/Parallelität)"
            category = "A"
        load = total_job_minutes if total_job_minutes > 0 else 1.0
        for cron in extract_crons(content):
            parts = cron.split()
            if len(parts) != 5 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            entries.append(
                {
                    "repo": repo_slug,
                    "display": display,
                    "workflow": wf_name,
                    "cron": cron,
                    "minute": int(parts[0]),
                    "hour": int(parts[1]),
                    "dom": parts[2],
                    "mon": parts[3],
                    "dow": parts[4],
                    "frequency": cron_frequency(parts),
                    "category": category,
                    "category_note": note,
                    "score": round(score, 1),
                    "job_minutes": round(total_job_minutes, 1),
                    "peak": total_peak,
                    "load": round(load, 1),
                    "weight": round(load * CATEGORY_FACTOR[category], 1),
                    "pulls": round(pulls, 1),
                    "cache_mb": meta["cache_mb"],
                    "it_files": meta["it_files"],
                    "compose_images": meta["compose_images"],
                    "testcontainers": meta["testcontainers"],
                    "has_deploy": meta["has_deploy"],
                }
            )
    return entries


def day_cron(cadence: int, group: int) -> str:
    if cadence <= 1:
        return "*"
    return f"{group + 1}-31/{cadence}"


def optimize(entries: list[dict], cadence: int) -> None:
    """Assign day groups (daily entries) and hours; mutate entries in place."""
    if not entries:
        return
    daily = [e for e in entries if e["frequency"] == "daily"]
    fixed = [e for e in entries if e["frequency"] != "daily"]
    n_daily = len(daily)
    min_cov = max(0, n_daily // (cadence * 24)) if cadence > 0 else 0
    rng = random.Random(284)

    def contribution(item: dict):
        return item["weight"], item["category"]

    def evaluate(state: dict) -> tuple[float, float]:
        dload = [[0.0] * 24 for _ in range(cadence)]
        dcount = [[0] * 24 for _ in range(cadence)]
        acount = [[0] * 24 for _ in range(cadence)]
        bcount = [[0] * 24 for _ in range(cadence)]
        fload = [0.0] * 24
        fcount = [0] * 24
        fac = [0] * 24
        fbc = [0] * 24
        for item in daily:
            g, h = state[id(item)]
            w, c = contribution(item)
            dload[g][h] += w
            dcount[g][h] += 1
            if c == "A":
                acount[g][h] += 1
            elif c == "B":
                bcount[g][h] += 1
        for item in fixed:
            _, h = state[id(item)]
            w, c = contribution(item)
            fload[h] += w
            fcount[h] += 1
            if c == "A":
                fac[h] += 1
            elif c == "B":
                fbc[h] += 1

        violations = 0
        max_load = 0.0
        group_totals = [0.0] * cadence
        for g in range(cadence):
            for h in range(24):
                total_load = dload[g][h] + fload[h]
                count = dcount[g][h] + fcount[h]
                ac = acount[g][h] + fac[h]
                bc = bcount[g][h] + fbc[h]
                group_totals[g] += dload[g][h]
                if dcount[g][h] < min_cov:
                    violations += (min_cov - dcount[g][h]) ** 2 * 400
                if count > 3:
                    violations += (count - 3) ** 2 * 500
                if ac > 1:
                    violations += (ac - 1) ** 2 * 500
                if ac > 0 and bc > 0:
                    violations += ac * bc * 500
                if bc > 2:
                    violations += (bc - 2) ** 2 * 300
                if ac > 0 and avail(h) == 0:
                    violations += ac * 3000
                max_load = max(max_load, total_load)
        var = sum((x - sum(group_totals) / cadence) ** 2 for x in group_totals) / max(cadence, 1)
        availability_penalty = 0.0
        for item in entries:
            _, h = state[id(item)]
            a = avail(h)
            if a < 2:
                mult = {"A": 3.0, "B": 1.0, "C": 0.3}[item["category"]]
                availability_penalty += item["weight"] * mult * (2 - a)
        score = violations * 1000 + max_load * 500 + var * 0.05 + availability_penalty * 20
        return score, max_load

    best_state = None
    best_score = float("inf")
    restarts = 2
    iterations = 60000
    for restart in range(restarts):
        state: dict[int, tuple[int, int]] = {}
        dload = [[0.0] * 24 for _ in range(cadence)]
        dcount = [[0] * 24 for _ in range(cadence)]
        acount = [[0] * 24 for _ in range(cadence)]
        bcount = [[0] * 24 for _ in range(cadence)]
        fload = [0.0] * 24
        fcount = [0] * 24
        fac = [0] * 24
        fbc = [0] * 24
        order = sorted(entries, key=lambda e: (-e["weight"], -e["load"], e["repo"], e["workflow"]))
        for item in order:
            c = item["category"]
            w = item["weight"]
            best_candidate = None
            if item["frequency"] == "daily":
                for g in range(cadence):
                    for h in range(24):
                        count = dcount[g][h] + 1 + fcount[h]
                        ac = acount[g][h] + fac[h] + (1 if c == "A" else 0)
                        bc = bcount[g][h] + fbc[h] + (1 if c == "B" else 0)
                        pen = 0
                        if count > 3:
                            pen += 5000
                        if ac > 1:
                            pen += 8000
                        if ac > 0 and bc > 0:
                            pen += 8000
                        if bc > 2:
                            pen += 4000
                        if c == "A" and avail(h) == 0:
                            pen += 10000
                        if dcount[g][h] < min_cov and dcount[g][h] + 1 < min_cov:
                            pen += 50 * (min_cov - dcount[g][h] - 1)
                        local_load = dload[g][h] + w + fload[h]
                        ap = 0.0
                        if avail(h) < 2:
                            ap = w * {"A": 3.0, "B": 1.0, "C": 0.3}[c] * (2 - avail(h))
                        trial = pen + local_load * 30 + sum(dload[g]) * 2 + ap * 20 + dcount[g][h] * 2
                        if best_candidate is None or trial < best_candidate[0]:
                            best_candidate = (trial, g, h)
                _, g, h = best_candidate
                state[id(item)] = (g, h)
                dload[g][h] += w
                dcount[g][h] += 1
                if c == "A":
                    acount[g][h] += 1
                elif c == "B":
                    bcount[g][h] += 1
            else:
                for h in range(24):
                    pen = 0
                    for g in range(cadence):
                        count = dcount[g][h] + fcount[h] + 1
                        ac = acount[g][h] + fac[h] + (1 if c == "A" else 0)
                        bc = bcount[g][h] + fbc[h] + (1 if c == "B" else 0)
                        if count > 3:
                            pen += 1000
                        if ac > 1:
                            pen += 2000
                        if ac > 0 and bc > 0:
                            pen += 2000
                        if bc > 2:
                            pen += 1000
                        if c == "A" and avail(h) == 0:
                            pen += 5000
                    local_load = max(dload[g][h] for g in range(cadence)) + fload[h] + w
                    ap = 0.0
                    if avail(h) < 2:
                        ap = w * {"A": 3.0, "B": 1.0, "C": 0.3}[c] * (2 - avail(h))
                    trial = pen + local_load * 30 + ap * 20
                    if best_candidate is None or trial < best_candidate[0]:
                        best_candidate = (trial, None, h)
                _, _, h = best_candidate
                state[id(item)] = (None, h)
                fload[h] += w
                fcount[h] += 1
                if c == "A":
                    fac[h] += 1
                elif c == "B":
                    fbc[h] += 1

        current, _ = evaluate(state)
        for step in range(iterations):
            temperature = max(0.2, 60.0 * (1 - step / iterations))
            if rng.random() < 0.5:
                item = rng.choice(entries)
                old = state[id(item)]
                g, h = old
                if item["frequency"] == "daily":
                    if rng.random() < 0.5:
                        g = rng.randrange(cadence)
                    else:
                        h = rng.randrange(24)
                    if rng.random() < 0.3:
                        g = rng.randrange(cadence)
                        h = rng.randrange(24)
                    new = (g, h)
                else:
                    new = (None, rng.randrange(24))
                if new == old:
                    continue
                state[id(item)] = new
                candidate, _ = evaluate(state)
                if candidate <= current or rng.random() < math.exp((current - candidate) / temperature):
                    current = candidate
                else:
                    state[id(item)] = old
            else:
                a, b = rng.sample(entries, 2)
                if (a["frequency"] == "daily") != (b["frequency"] == "daily"):
                    continue
                oa, ob = state[id(a)], state[id(b)]
                if oa == ob:
                    continue
                state[id(a)], state[id(b)] = ob, oa
                candidate, _ = evaluate(state)
                if candidate <= current or rng.random() < math.exp((current - candidate) / temperature):
                    current = candidate
                else:
                    state[id(a)], state[id(b)] = oa, ob
        if current < best_score:
            best_score = current
            best_state = dict(state)

    # Commit assignments and stagger minutes.
    used_minutes: dict[int, set[int]] = {h: set() for h in range(24)}
    for g in range(cadence):
        for h in range(24):
            group_items = [e for e in daily if best_state[id(e)] == (g, h)]
            if not group_items:
                continue
            group_items.sort(key=lambda e: ({"A": 0, "B": 1, "C": 2}[e["category"]], -e["load"], e["repo"]))
            k = len(group_items)
            if k == 1:
                minutes = [group_items[0]["minute"] % MINUTE_SLOTS]
            else:
                base = ((h * 7) + (g * 5)) % 16
                minutes = [base, base + 30] if k == 2 else [base, base + 20, base + 40]
            for item, minute in zip(group_items, minutes):
                item["group"] = g
                item["new_hour"] = h
                item["new_minute"] = minute
                used_minutes[h].add(minute)
    for item in fixed:
        _, h = best_state[id(item)]
        base = (h * 11) % 16
        candidates = [(base + k * 15) % MINUTE_SLOTS for k in range(4)]
        minute = next((m for m in candidates if m not in used_minutes[h]), None)
        if minute is None:
            minute = next(m for m in range(MINUTE_SLOTS) if m not in used_minutes[h])
        used_minutes[h].add(minute)
        item["group"] = None
        item["new_hour"] = h
        item["new_minute"] = minute

    for item in entries:
        _, h = best_state[id(item)]
        if item["frequency"] == "daily":
            dom = day_cron(cadence, item["group"]) if cadence > 1 else item["dom"]
            mon = "*" if cadence > 1 else item["mon"]
            dow = "*" if cadence > 1 else item["dow"]
        else:
            dom, mon, dow = item["dom"], item["mon"], item["dow"]
        item["new_cron"] = f"{item['new_minute']} {h} {dom} {mon} {dow}"


def local_time(cron_hour: int, minute: int, tz_name: str) -> str:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = datetime.timezone.utc
    now = datetime.datetime.now(datetime.timezone.utc)
    dt = now.replace(hour=cron_hour, minute=minute, second=0, microsecond=0).astimezone(tz)
    return dt.strftime("%H:%M")


def build_report(entries: list[dict], cadence: int, args: argparse.Namespace, repo_count: int, scheduled_repos: int) -> str:
    lines = []
    lines.append("# GitHub Actions Cron Schedule Proposal")
    lines.append("")
    lines.append(f"- Generated: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}")
    scope = f"local `{args.local}`" if args.local else (f"repos {', '.join(args.repo)}" if args.repo else f"owner `{args.owner or 'gh user'}`")
    lines.append(f"- Scope: {scope} — {repo_count} repositories scanned, {scheduled_repos} with scheduled workflows, {len(entries)} scheduled entries")
    lines.append(f"- Cadence: every {cadence} day(s) for daily workflows; weekly/custom day fields are preserved")
    lines.append(f"- Local timezone: `{args.tz}` (cron is UTC)")
    lines.append("- Read-only proposal: no workflow files were changed.")
    lines.append("")
    lines.append("## Weighting & Categories")
    lines.append("")
    lines.append("| Weight | Factor | Score points (0-10) |")
    lines.append("|---:|---|---|")
    lines.append("| 30 % | Docker pulls (Helm + images) | `pulls = compose images + local subcharts + OCI deps + app chart (if deploy)`; `min(10, pulls * 10 / 15)` |")
    lines.append("| 30 % | Integration tests | Testcontainers in POM = 4; compose file = 3; `*IT.java` classes `min(3, n/3)`; max 10 |")
    lines.append("| 20 % | GitHub cache | master Maven cache (`actions/caches`, MB) / 40; fallback 200 MB for Maven projects; max 10 |")
    lines.append("| 20 % | Runner load | `min(8, job minutes / 5) + min(2, peak parallel jobs / 6)` |")
    lines.append("")
    lines.append("`score = 10 * (0.30 * pulls + 0.30 * it + 0.20 * cache + 0.20 * runner)` → **A ≥ 55**, **B 35–54.9**, **C < 35**. Matrix/high-parallel workflows (peak ≥ 6 or ≥ 40 job-min) are treated as **A**.")
    lines.append("")
    lines.append("## GitHub Capacity Windows")
    lines.append("")
    lines.append("| UTC window | Window | Rule |")
    lines.append("|---|---|---|")
    lines.append("| 22:00–06:59 | **Off-Peak** (best availability) | preferred for A and weekly jobs |")
    lines.append("| 07:00–12:59 | **Transition** | A allowed; B/C preferred |")
    lines.append("| 13:00–21:59 | **Peak** (US business + EU afternoon) | **no A jobs**; B/C only |")
    lines.append("")
    lines.append("Minute-level `schedule` triggers are unreliable (GitHub delays/drops scheduled runs under load); the proposal spaces jobs across hours, caps 3 jobs per hour and staggers minutes within the hour.")
    lines.append("")
    lines.append("## Classification")
    lines.append("")
    lines.append("| Repo | Workflow | Frequency | Class | Score | Job-min | Peak | Cache MB | IT classes | Compose images | Pulls | Testcontainers |")
    lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|:---:|")
    for item in sorted(entries, key=lambda e: (-e["score"], e["display"], e["workflow"], e["cron"])):
        lines.append(
            f"| {item['display']} | {item['workflow']} | {item['frequency']} | {item['category']} | {item['score']:.1f} | "
            f"{item['job_minutes']:.1f} | {item['peak']} | {item['cache_mb']:.1f} | {item['it_files']} | "
            f"{item['compose_images']} | {item['pulls']:.0f} | {'yes' if item['testcontainers'] else '–'} |"
        )
    lines.append("")
    lines.append("## Proposed Schedule")
    lines.append("")
    lines.append("| Repo | Workflow | Class | Job-min | Current cron (UTC) | Proposed cron (UTC) | Local | Day group | Note |")
    lines.append("|---|---|---:|---:|---|---|---|---|---|")
    for item in sorted(entries, key=lambda e: (e["new_hour"], e["new_minute"], e["display"], e["workflow"])):
        group = f"day {item['group'] + 1}/{cadence}" if item["group"] is not None and cadence > 1 else ("fixed day" if item["group"] is None and item["frequency"] != "daily" else "daily")
        note = item.get("category_note") or ("weekly/fixed day preserved" if item["frequency"] != "daily" else "")
        lines.append(
            f"| {item['display']} | {item['workflow']} | {item['category']} | {item['load']:.1f} | `{item['cron']}` | "
            f"`{item['new_cron']}` | {local_time(item['new_hour'], item['new_minute'], args.tz)} | {group} | {note} |"
        )
    lines.append("")
    lines.append("## Load Summary")
    lines.append("")
    if cadence == 1:
        lines.append("| UTC hour | Capacity | Count | Load (job-min) |")
        lines.append("|---|---|---:|---:|")
        for h in range(24):
            items = [e for e in entries if e["new_hour"] == h]
            lines.append(f"| {h:02d}:00 | {avail_label(h)} | {len(items)} | {sum(e['load'] for e in items):.1f} |")
        lines.append("")
        lines.append(f"- Maximum hourly load: **{max(sum(e['load'] for e in entries if e['new_hour'] == h) for h in range(24)):.1f}** job-min; peak-window A jobs: {sum(1 for e in entries if e['category'] == 'A' and avail(e['new_hour']) == 0)}.")
    else:
        lines.append("| Day group | Cron day pattern | Daily entries | Total load (job-min) | Max hourly load |")
        lines.append("|---|---|---:|---:|---:|")
        for g in range(cadence):
            items = [e for e in entries if e["group"] == g]
            hourly = [sum(e["load"] for e in items if e["new_hour"] == h) for h in range(24)]
            lines.append(f"| {g + 1}/{cadence} | `{day_cron(cadence, g)}` | {len(items)} | {sum(e['load'] for e in items):.1f} | {max(hourly) if hourly else 0:.1f} |")
        fixed = [e for e in entries if e["group"] is None]
        if fixed:
            lines.append("")
            lines.append(f"- Weekly/fixed-day entries ({len(fixed)}, {sum(e['load'] for e in fixed):.1f} job-min) keep their day fields and are placed in off-peak/low-load hours; they are treated conservatively as load in every day group for slot constraints.")
        lines.append("")
        lines.append("### Hourly load per day group (job-min)")
        lines.append("")
        header = "| UTC hour | " + " | ".join(f"Day {g + 1}" for g in range(cadence)) + (" | Fixed" if fixed else "") + " |"
        lines.append(header)
        lines.append("|---|" + "---:|" * (cadence + (1 if fixed else 0)))
        for h in range(24):
            vals = []
            for g in range(cadence):
                vals.append(sum(e["load"] for e in entries if e["group"] == g and e["new_hour"] == h))
            if fixed:
                vals.append(sum(e["load"] for e in fixed if e["new_hour"] == h))
            lines.append(f"| {h:02d}:00 | " + " | ".join(f"{v:.1f}" for v in vals) + " |")
    lines.append("")
    lines.append("## Cadence & Cron Notes")
    lines.append("")
    if cadence == 1:
        lines.append("- Daily schedules stay daily; only hour/minute (and offset) are proposed.")
    else:
        lines.append(f"- Daily schedules are split across {cadence} day groups with day-of-month steps `1-31/{cadence}` … `{cadence}-31/{cadence}`; each group runs every ~{cadence} days.")
        lines.append("- Cron day-of-month steps reset at month boundaries (e.g. day 30 -> day 2); exact multi-day intervals are not calendar-perfect.")
        lines.append("- Weekly/custom day fields are preserved; review their overlap with day groups after applying.")
    lines.append("- Cron is UTC; local display shifts by 1 h at DST transitions.")
    lines.append("- Apply changes only after explicit approval (feature branch/PR per repo).")
    lines.append("")
    return "\n".join(lines) + "\n"


def main() -> None:
    args = parse_args()
    repos = discover_repos(args)
    if not repos:
        sys.exit("No repositories with GitHub Actions workflows found")
    entries = collect_entries(args, repos)
    if not entries:
        sys.exit("No scheduled workflows found")
    optimize(entries, args.cadence)
    scheduled_repos = len({e["repo"] for e in entries})
    report = build_report(entries, args.cadence, args, len(repos), scheduled_repos)
    if not args.no_report:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report, encoding="utf-8")
    peak_a = sum(1 for e in entries if e["category"] == "A" and avail(e["new_hour"]) == 0)
    print(f"Repositories scanned: {len(repos)}  with schedule: {scheduled_repos}  Scheduled entries: {len(entries)}  Cadence: every {args.cadence} day(s)")
    print(f"Categories: A={sum(1 for e in entries if e['category'] == 'A')} B={sum(1 for e in entries if e['category'] == 'B')} C={sum(1 for e in entries if e['category'] == 'C')}")
    print(f"Peak-window A jobs: {peak_a}")
    if not args.no_report:
        print(f"Report written to {args.out}")


if __name__ == "__main__":
    main()
