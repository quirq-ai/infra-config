#!/usr/bin/env python3
"""qqcfg: validate and generate quirq infra (qq) config. The small counterpart of Chromium's lucicfg.

    python3 tools/qqcfg.py validate [--todos]   schema, cross-references, policy invariants,
                                                and generated files in sync. Exit 1 on any error.
    python3 tools/qqcfg.py generate             rewrite generated/<backend>/ from config/.
    python3 tools/qqcfg.py get AREA [KEY.PATH]  print an area, or one value in it, as JSON, for readers
                                                outside Python (the scorecard reads org budget this way).
    python3 tools/qqcfg.py deliver REPO DIR     copy REPO's generated workflows into the checkout at DIR.
    python3 tools/qqcfg.py check-delivered REPO DIR   fail if DIR's workflows drift from what REPO gets.
    python3 tools/qqcfg.py add-repo REPO --kind KIND [--kind KIND] --description TEXT
                                                add a product repo to repos.toml with a presubmit and a
                                                post-submit builder in pipelines.toml, then generate.
    python3 tools/qqcfg.py remove-repo REPO     take a product repo and its builders out, then generate.

--root DIR names the data (DIR/config, DIR/generated); code and schema always come from this checkout,
so a user org's data-only qq-config validates the same way (README, "A user's own org").

Config is TOML: parsed, never executed. Needs Python 3.11+ (tomllib) and jsonschema (requirements.in, locked with hashes in requirements.txt).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Code and schema always come from this checkout. --root only names where the data (config/,
# generated/) lives, so a user org's data-only qq-config repo is checked against quirq's schema.
SCHEMA_DIR = ROOT / "schema"

# Every area must exist. Adding an area means adding config/<area>.toml and schema/<area>.schema.json.
REQUIRED_AREAS = ("org", "kinds", "repos", "pipelines", "gate", "flakes", "auto_revert",
                  "rollers", "channels", "fuzz", "postmortem", "health", "perf")

# The thirteen quirq infra repos (plan §5.5; D3 builds them all). org.toml [[infra_repo]] must list
# exactly these. Renaming, adding or dropping one is a plan change, so it is a change to this line.
QQ_REPOS = ("qq", "sync", "recipes", "infra-config", "test-pipelines", "gate", "toolchains",
            "remote-build", "gardener", "rollers", "release", "installer", "perf")
QUIRQ_HOST = "github.com/quirq-ai"
# Any other org (the one-command setup) keeps its config in one data-only repo, and lists exactly
# that repo as its only infra repo: it runs quirq's tools at pinned commits and builds none of them.
USER_CONFIG_REPO = "qq-config"


CODE_HOST_RE = re.compile(r"github\.com/[a-z0-9-]+")  # fullmatch: the schema's $ allows a trailing newline
# A quirq-ai tool pinned by commit (timing, sink): no dots in any path segment, no Unicode, no trailing newline.
TOOL_PIN_RE = re.compile(r"quirq-ai/[a-z0-9_-]+(/[a-z0-9_-]+)*@[0-9a-f]{40}")


def is_quirq(cfg: dict) -> bool:
    # GitHub owner names are case-insensitive, so Quirq-AI is quirq-ai and keeps every quirq-ai rule.
    return cfg["org"]["org"]["code_host"].lower() == QUIRQ_HOST


def config_repo(cfg: dict) -> str:
    """owner/name of the repo that holds this config: quirq-ai/infra-config, or <org>/qq-config."""
    owner = cfg["org"]["org"]["code_host"].rsplit("/", 1)[-1]
    return f"{owner}/{'infra-config' if is_quirq(cfg) else USER_CONFIG_REPO}"

# Settled policy that config alone cannot loosen. Changing these lines is itself a policy change,
# and this file is a policy path (CODEOWNERS), so it needs the policy-owner.
AUTO_REVERT_DAILY_CAP = 10  # suraj's number (D5); counting reverts created is a default he can change
LUCI_CAPS = {  # failure type: (max reverts created per day, max auto-submitted per day); luci-bisection.cfg
    "build_failure": (10, 4),
    "test_failure": (10, 0),
}
MAX_CULPRIT_AGE_HOURS = 6
AGENT_ALONE_CLASSES = {"clean-revert", "dependency-roll", "docs"}
HUMAN_APPROVALS = {"human-owner", "policy-owner"}
UNLANDED_TRIGGERS = {"change", "queue"}  # run code from an open change, before it lands

# A TODO names who decides (suraj or expert) and, optionally, the version that needs it: "suraj, v0".
TODO_RE = re.compile(r"TODO\((suraj|expert)(?:,\s*(v\d+))?\):\s*(.+)")


class ConfigError(Exception):
    pass


# --- loading ---------------------------------------------------------------------------------

def load(root: Path) -> dict:
    cfg = {}
    for path in sorted((root / "config").glob("*.toml")):
        try:
            cfg[path.stem] = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"config/{path.name}: {e}") from None
    return cfg


def by_name(items: list[dict]) -> dict[str, dict]:
    return {i["name"]: i for i in items}


# --- checks ----------------------------------------------------------------------------------

def check_schema(root: Path, cfg: dict, err) -> None:
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    schemas = {p.name.removesuffix(".schema.json"): json.loads(p.read_text())
               for p in SCHEMA_DIR.glob("*.schema.json")}
    registry = Registry().with_resources(
        (s["$id"], Resource.from_contents(s)) for s in schemas.values())
    for area in REQUIRED_AREAS:
        if area not in cfg:
            err(f"config/{area}.toml: required area is missing")
    for area in sorted((set(schemas) - {"area"}) | set(cfg)):
        if area not in schemas:
            err(f"config/{area}.toml: no schema/{area}.schema.json")
            continue
        if area not in cfg:
            if area not in REQUIRED_AREAS:
                err(f"schema/{area}.schema.json: no config/{area}.toml")
            continue
        validator = Draft202012Validator(schemas[area], registry=registry)
        for e in sorted(validator.iter_errors(cfg[area]), key=lambda e: list(map(str, e.absolute_path))):
            where = "/".join(str(p) for p in e.absolute_path) or "(top level)"
            err(f"config/{area}.toml: {where}: {e.message}")
        if cfg[area].get("area", {}).get("name") != area:
            err(f"config/{area}.toml: [area] name must be {area!r}")


def check_refs(root: Path, cfg: dict, err) -> None:
    backends = by_name(cfg["org"]["backend"])
    toolchains = by_name(cfg["kinds"]["toolchain"])
    kinds = by_name(cfg["kinds"]["kind"])
    repos = by_name(cfg["repos"]["repo"])
    pools = by_name(cfg["org"]["pool"])
    scopes = by_name(cfg["org"]["secret_scope"])
    chans = cfg["channels"]["channel"]
    signals = by_name(cfg["health"]["signal"])
    builders = cfg["pipelines"]["builder"]
    defaults = cfg["pipelines"]["defaults"]
    events = {t["event"] for t in cfg["postmortem"]["trigger"]}

    for label, items in [("backends", cfg["org"]["backend"]), ("toolchains", cfg["kinds"]["toolchain"]),
                         ("kinds", cfg["kinds"]["kind"]), ("repos", cfg["repos"]["repo"]),
                         ("org pools", cfg["org"]["pool"]), ("pipelines builders", builders),
                         ("channels", chans), ("health signals", cfg["health"]["signal"]),
                         ("fuzz schedules", cfg["fuzz"]["schedule"]), ("rollers", cfg["rollers"]["roller"]),
                         ("perf benchmarks", cfg["perf"]["benchmark"]),
                         ("org infra repos", cfg["org"]["infra_repo"]),
                         ("health probes", cfg["health"]["probe"])]:
        names = [i["name"] for i in items]
        for dup in sorted({n for n in names if names.count(n) > 1}):
            err(f"{label}: duplicate name {dup!r}")

    for where, b in [("org default_backend", cfg["org"]["org"]["default_backend"]),
                     ("pipelines defaults backend", defaults["backend"]),
                     ("gate merge_queue backend", cfg["gate"]["merge_queue"]["backend"]),
                     *((f"pipelines: builder {x['name']!r} backend", x["backend"]) for x in builders if "backend" in x)]:
        if b not in backends:
            err(f"{where}: unknown backend {b!r} (see org.toml [[backend]])")
    infra = by_name(cfg["org"]["infra_repo"])
    host = cfg["org"]["org"]["code_host"]
    if not CODE_HOST_RE.fullmatch(host):
        err(f"org: code_host {host!r} must be exactly github.com/<org>, owner in lower case")
    for what, pin in (("timing", defaults["timing"]), ("results sink", defaults["results"]["sink"])):
        if not TOOL_PIN_RE.fullmatch(pin):
            err(f"pipelines: defaults {what} {pin!r} must be a quirq-ai tool pinned by commit")
    if is_quirq(cfg) and host != QUIRQ_HOST:
        err(f"org: write code_host as {QUIRQ_HOST!r}, not {host!r}")
    if root.resolve() == ROOT and not is_quirq(cfg):
        err(f"org: this checkout is quirq's own config, so code_host must be {QUIRQ_HOST!r}; "
            "a user org's qq-config is checked with --root")
    if is_quirq(cfg):
        for name in QQ_REPOS:
            if name not in infra:
                err(f"org: infra repo {name!r} is missing (plan §5.5 lists thirteen)")
        for name in infra:
            if name not in QQ_REPOS:
                err(f"org: infra repo {name!r} is not one of the plan's thirteen")
    elif list(infra) != [USER_CONFIG_REPO]:
        err(f"org: an org other than {QUIRQ_HOST} lists exactly one infra repo, {USER_CONFIG_REPO!r}; "
            f"got {sorted(infra)}")
    for name, r in infra.items():
        if r["source"] != f"{host}/{name}":
            err(f"org: infra repo {name!r} source must be {host}/{name}")
        if name in repos:
            err(f"org: {name!r} is both an infra repo and a product repo (repos.toml)")
    for k in kinds.values():
        if "toolchain" in k and k["toolchain"] not in toolchains:
            err(f"kinds: {k['name']}: unknown toolchain {k['toolchain']!r}")
    for t in cfg["fuzz"]["engine"]:
        if t not in toolchains:
            err(f"fuzz: engine for unknown toolchain {t!r}")

    for pool in pools.values():
        for s in pool["secrets"]:
            if s not in scopes:
                err(f"org: pool {pool['name']!r} names unknown secret scope {s!r}")
    if cfg["health"]["posthog"]["secret_scope"] not in scopes:
        err("health: posthog secret_scope is not an org.toml secret_scope")

    chan_names = [c["name"] for c in chans]
    queued = {}
    for b in cfg["pipelines"]["builder"]:
        if b.get("generate") and "queue" in b["triggers"]:
            queued.setdefault(b["repo"], []).append(b["name"])
    for repo, names in queued.items():
        if len(names) > 1:
            err(f"pipelines: {repo} has several generated queue builders {names}; the gate timing step "
                "needs exactly one per repo (V0-GAT-04), so mark which finishes last first")
    for k in kinds.values():
        if "test_reports" in k and "test" not in k.get("interim", {}):
            err(f"kinds: {k['name']}: test_reports without an interim test command that writes them")
    for r in repos.values():
        if r["source"] != f"{host}/{r['name']}":
            err(f"repos: {r['name']}: source must be {host}/{r['name']}")
        for k in r["kinds"]:
            if k not in kinds:
                err(f"repos: {r['name']}: unknown kind {k!r} (see kinds.toml)")
            elif kinds[k]["phase"] != "year-one":
                err(f"repos: {r['name']}: kind {k!r} is phase {kinds[k]['phase']!r}, not available yet")
        for c in r["channels"]:
            if c not in chan_names:
                err(f"repos: {r['name']}: unknown channel {c!r}")

    max_minutes = cfg["gate"]["admission"]["max_minutes"]
    for b in builders:
        where = f"pipelines: builder {b['name']!r}"
        repo = repos.get(b["repo"])
        if repo is None:
            err(f"{where}: unknown repo {b['repo']!r}")
            continue
        for k in b["kinds"]:
            if k not in repo["kinds"]:
                err(f"{where}: kind {k!r} is not one of repo {repo['name']!r}'s kinds")
        offered = set().union(*(kinds[k]["capabilities"] for k in b["kinds"] if k in kinds))
        for cap in b["capabilities"]:
            if cap not in offered:
                err(f"{where}: no kind in {b['kinds']} offers capability {cap!r}")
        if b["pool"] not in pools:
            err(f"{where}: unknown pool {b['pool']!r}")
        if "channel" in b and b["channel"] not in chan_names:
            err(f"{where}: unknown channel {b['channel']!r}")
        if b.get("blocking") and b.get("timeout_minutes", defaults["timeout_minutes"]) > max_minutes:
            err(f"{where}: a blocking builder may not run longer than gate admission max_minutes ({max_minutes})")
        if (b.get("generate") and b["pipeline"] == "presubmit"
                and b.get("timeout_minutes", defaults["timeout_minutes"]) > max_minutes):
            err(f"{where}: its org-required copy may not run longer than gate admission max_minutes"
                f" ({max_minutes}); gate's pinned presubmit rulesets refuse it")

    stub_names = {f"qq-{b['name']}.yml" for b in builders}
    for repo in cfg["repos"]["repo"]:
        files = [o["file"] for o in repo.get("other_qq_workflows", [])]
        if len(files) != len(set(files)):
            err(f"repos: {repo['name']}: other_qq_workflows lists a file twice")
        for name in files:
            if name in stub_names or name.startswith(REQUIRED):
                err(f"repos: {repo['name']}: other_qq_workflows {name!r} is a generated builder's stub")
    for r in repos:
        mine = [b for b in builders if b["repo"] == r]
        if not any(b["pipeline"] == "presubmit" and b.get("blocking")
                   and {"change", "queue"} <= set(b["triggers"]) for b in mine):
            err(f"repos: {r}: needs a blocking presubmit builder triggered on change and queue")
        if cfg["gate"]["admission"]["needs_postsubmit_mirror"] and not any(b["pipeline"] == "postsubmit" for b in mine):
            err(f"repos: {r}: needs a postsubmit builder (gate admission needs a post-submit mirror)")
        if chan_names[0] in repos[r]["channels"] and not any(
                b["pipeline"] == "release" and b.get("channel") == chan_names[0] for b in mine):
            err(f"repos: {r}: ships on {chan_names[0]!r} but has no release builder for it")

    if chans[0]["from"] != cfg["channels"]["source"]["ref"]:
        err(f"channels: {chans[0]['name']!r} must come from source ref {cfg['channels']['source']['ref']!r}")
    for prev, ch in zip(chans, chans[1:]):
        if ch["from"] != prev["name"]:
            err(f"channels: {ch['name']!r} must come from {prev['name']!r}, the channel before it")
    for ch in chans:
        for s in ch["promotion"]["health_signals"]:
            if s not in signals:
                err(f"channels: {ch['name']!r} names unknown health signal {s!r}")

    for label, items, key in [("health signal", cfg["health"]["signal"], "repos"),
                              ("roller", cfg["rollers"]["roller"], "repos"),
                              ("fuzz schedule", cfg["fuzz"]["schedule"], "repo"),
                              ("perf benchmark", cfg["perf"]["benchmark"], "repo")]:
        for item in items:
            for r in item[key] if isinstance(item[key], list) else [item[key]]:
                if r not in repos:
                    err(f"{label} {item['name']!r}: unknown repo {r!r}")
    budgets = [b["repo"] for b in cfg["perf"].get("budget", [])]
    for dup in sorted({r for r in budgets if budgets.count(r) > 1}):
        err(f"perf: more than one [[budget]] for repo {dup!r}")
    for b in cfg["perf"].get("budget", []):
        if any(part in (".", "..") for part in b["dist"].split("/")):
            err(f"perf budget for {b['repo']!r}: dist {b['dist']!r} must stay inside the repo checkout")
    for r in budgets:
        if r not in repos:
            err(f"perf budget: unknown repo {r!r}")
        elif not any(b["repo"] == r and b["pipeline"] == "presubmit" and "build" in b["capabilities"]
                     and b.get("generate") for b in builders):
            err(f"perf budget for {r!r}: no generated presubmit builder with a build step to check it in")
    pin = defaults.get("perf", {}).get("budget")
    if pin is not None and not (TOOL_PIN_RE.fullmatch(pin) and pin.startswith("quirq-ai/perf/budget@")):
        err(f"pipelines: defaults perf budget {pin!r} must be quirq-ai/perf/budget pinned by commit")
    for p in cfg["health"]["probe"]:
        if p["repo"] not in repos:
            err(f"health probe {p['name']!r}: unknown repo {p['repo']!r}")
    for r in repos.values():
        if chan_names[0] in r["channels"] and not any(p["repo"] == r["name"] for p in cfg["health"]["probe"]):
            err(f"health: repo {r['name']!r} ships on {chan_names[0]!r} but has no probe (a missing signal holds it)")
    canary = cfg["health"]["canary"]
    for name in canary["soak_signals"]:
        if name not in signals:
            err(f"health: canary soak_signals names unknown health signal {name!r}")
    if canary["soak_probe_interval_minutes"] > canary["soak_minutes"]:
        err("health: canary soak_probe_interval_minutes is longer than soak_minutes, so the soak "
            "would probe at most once")
    for s in cfg["health"]["signal"]:
        if s["phase"] == "v0" and s["source"] != "ci":
            err(f"health signal {s['name']!r}: v0 uses CI signals only; {s['source']!r} signals are phase v1")
    pt = cfg["fuzz"]["property_tests"]
    for tc in (k for k, v in pt.items() if isinstance(v, str)):
        if tc not in toolchains:
            err(f"fuzz: property_tests library for unknown toolchain {tc!r}")
    tested = {kinds[k]["toolchain"] for r in repos.values() for k in r["kinds"]
              if k in kinds and "test" in kinds[k]["capabilities"] and "toolchain" in kinds[k]}
    for tc in sorted(tested - set(pt)):
        err(f"fuzz: property_tests names no library for toolchain {tc!r}, which a repo tests with")
    if pt["gate_minutes"] > pt["canary_minutes"]:
        err("fuzz: property_tests gate_minutes may not exceed canary_minutes")
    if cfg["fuzz"]["canary_smoke"]["duration_minutes"] < pt["canary_minutes"]:
        err("fuzz: canary_smoke duration_minutes must cover property_tests canary_minutes")
    template = cfg["postmortem"]["policy"]["template"]
    # quirq-ai keeps its template beside its config; a user's data-only qq-config uses quirq's.
    if not ((root if is_quirq(cfg) else ROOT) / template).is_file():
        err(f"postmortem: template {template!r} does not exist in this repo")
    labels = cfg["postmortem"].get("labels")
    if labels:   # a record naming a configured channel or signal must be able to show it
        for c in chans:
            if c["name"] not in labels["channel"]:
                err(f"postmortem: labels channel does not list channel {c['name']!r} (channels.toml)")
        for sname in sorted(signals):
            if sname not in labels["signal"]:
                err(f"postmortem: labels signal does not list health signal {sname!r} (health.toml)")
    trig = [e["event"] for e in cfg["postmortem"]["trigger"]]
    for dup in sorted({e for e in trig if trig.count(e) > 1}):
        err(f"postmortem: duplicate trigger event {dup!r}")
    kinds_named = [k for t in cfg["postmortem"]["trigger"] for k in t.get("records", [])]
    for dup in sorted({k for k in kinds_named if kinds_named.count(k) > 1}):
        err(f"postmortem: failure record kind {dup!r} is named by more than one trigger")
    # Every record kind the schema knows belongs to one trigger, so the gardener never meets a
    # failure record that no trigger names (it does not guess).
    kinds_known = json.loads((SCHEMA_DIR / "postmortem.schema.json").read_text())[
        "properties"]["trigger"]["items"]["properties"]["records"]["items"]["enum"]
    for missing in [k for k in kinds_known if k not in kinds_named]:
        err(f"postmortem: no [[trigger]] records names failure record kind {missing!r}")
    for s in cfg["fuzz"]["schedule"]:
        if s["pool"] not in pools:
            err(f"fuzz schedule {s['name']!r}: unknown pool {s['pool']!r}")
    for e in cfg["gate"]["tree_status"]["closes_on"]:
        if e not in events:
            err(f"gate: tree_status closes_on {e!r} is not a postmortem.toml trigger event")

    for r in cfg["auto_revert"]["policy"]["auto_land_repos"]:
        if r not in repos:
            err(f"auto_revert: auto_land_repos names unknown repo {r!r} (see repos.toml)")


def check_policy(cfg: dict, err) -> int:
    """Settled policy. Returns the number of invariants checked."""
    pools = by_name(cfg["org"]["pool"])
    chans = by_name(cfg["channels"]["channel"])
    classes = by_name(cfg["gate"]["change_class"])
    ar = cfg["auto_revert"]
    checks = 0

    def inv(ok: bool, msg: str) -> None:
        nonlocal checks
        checks += 1
        if not ok:
            err(f"policy: {msg}")

    inv(bool(cfg["org"]["roles"]["policy-owner"]), "org.toml [roles] policy-owner must name someone")
    stable = chans.get("stable", {}).get("promotion", {})
    inv(stable.get("approval") == "policy-owner", "promotion to stable needs the policy-owner (suraj)")
    inv(chans.get("canary", {}).get("audience") == ["agents"], "canary is for agents only")
    inv(chans.get("canary", {}).get("unattended") is True, "the daily canary deploy runs unattended")
    inv(sorted(chans.get("dev", {}).get("audience", [])) == ["agents", "humans"], "dev is for humans plus agents")
    for ch in chans.values():
        if ch["audience"] != ["agents"]:
            inv(ch["promotion"]["approval"] in HUMAN_APPROVALS,
                f"channel {ch['name']!r} reaches people, so a human owner approves promotion into it")
    inv(all(r["visibility"] == "public" for r in cfg["repos"]["repo"]), "public repos only for now")
    alone = {c["name"] for c in classes.values() if c["approval"] == "none"}
    inv(alone <= AGENT_ALONE_CLASSES,
        f"agents may land alone only {sorted(AGENT_ALONE_CLASSES)}; got {sorted(alone - AGENT_ALONE_CLASSES)}")
    inv(classes.get("policy", {}).get("approval") == "policy-owner", "policy changes need the policy-owner (suraj)")
    inv(cfg["gate"]["verification_surface"]["author_may_approve"] is False,
        "an author may not approve their own verification-surface change")
    cap = ar["policy"]["daily_cap"]
    inv(cap <= AUTO_REVERT_DAILY_CAP, f"auto_revert daily_cap may not exceed {AUTO_REVERT_DAILY_CAP}")
    inv(ar["policy"]["window_hours"] >= 24,
        "auto_revert window_hours may not be under 24, or daily_cap would allow more than "
        f"{AUTO_REVERT_DAILY_CAP} reverts a day")
    inv(ar["policy"]["only_clean_reverts"] is True,
        "auto_revert may land only clean reverts; a revert that needs edits is a normal change")
    for ftype, (create, submit) in LUCI_CAPS.items():
        caps = ar[ftype]
        inv(caps["create_daily_limit"] <= min(create, cap),
            f"auto_revert {ftype} create_daily_limit may not exceed {create} or daily_cap")
        inv(caps["submit_daily_limit"] <= min(submit, caps["create_daily_limit"]),
            f"auto_revert {ftype} submit_daily_limit may not exceed {submit} or the create limit")
        inv(caps["max_culprit_age_hours"] <= MAX_CULPRIT_AGE_HOURS,
            f"auto_revert {ftype} max_culprit_age_hours may not exceed {MAX_CULPRIT_AGE_HOURS}")
    inv(not pools.get("untrusted", {"secrets": ["missing"]})["secrets"], "the untrusted pool holds no secrets")
    for b in cfg["pipelines"]["builder"]:
        if b["pipeline"] == "presubmit" or UNLANDED_TRIGGERS & set(b["triggers"]):
            inv(not pools.get(b["pool"], {}).get("secrets", ["?"]),
                f"builder {b['name']!r} runs PR code (presubmit or a change/queue trigger), "
                "so its pool may hold no secrets")
        if b["pipeline"] == "release":
            # Every builder trigger fires without a person, so a release builder may feed only a
            # channel that promotes without one. Builds reach dev and stable by approved promotion.
            target = chans.get(b.get("channel"), {}).get("promotion", {}).get("approval")
            inv(target == "none",
                f"release builder {b['name']!r} would deploy to {b.get('channel')!r} on a trigger, "
                "but promotion into that channel needs approval (channels.toml)")
        if b["pipeline"] == "postsubmit":
            inv(b.get("cancel_in_progress") is not True, f"postsubmit builder {b['name']!r} is never cancelled")
    for s in cfg["fuzz"]["schedule"]:
        if s["mode"] == "code-change":
            inv(not pools.get(s["pool"], {}).get("secrets", ["?"]),
                f"fuzz schedule {s['name']!r} runs PR code, so its pool may hold no secrets")
    return checks


# --- generation (one backend: github; one example: builders with generate = true) -------------
# Everything GitHub-specific in this repo's tooling lives in this section.

CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"  # v7.0.1, pinned by commit (plan P5)
GITHUB_EVENTS = {"change": "pull_request", "queue": "merge_group", "land": "push"}
GENERATABLE = {"presubmit", "postsubmit"}  # release builders wait for the release executor (V0-REL-03)
WORKFLOWS = ".github/workflows"            # where deliver puts them in a product repo
DIGEST = "# qq-digest: sha256:"

# A step that fails when any delivered qq-*.yml no longer matches its digest line: a fast local signal.
# A PR can edit this step away in its own stub, so the binding check is check_delivered, run from
# this repo by .github/workflows/qq-drift.yml as an org-required workflow the PR cannot edit.
DRIFT_CHECK_TEMPLATE = r"""python3 - <<'PY'
import hashlib, pathlib, sys
bad = []
for p in sorted(pathlib.Path(".github/workflows").glob("qq-*.yml")):
    lines = p.read_text().splitlines(keepends=True)
    want = [l[len("# qq-digest: sha256:"):].strip() for l in lines if l.startswith("# qq-digest: sha256:")]
    body = "".join(l for l in lines if not l.startswith("# qq-digest: "))
    if want != [hashlib.sha256(body.encode()).hexdigest()]:
        bad.append(str(p))
for p in bad:
    print(f"::error file={p}::{p} was edited by hand. Change @CONFIG_REPO@ and redeliver it.")
sys.exit(1 if bad else 0)
PY"""


def drift_check(repo: str) -> str:
    return DRIFT_CHECK_TEMPLATE.replace("@CONFIG_REPO@", repo)


DRIFT_CHECK = drift_check("quirq-ai/infra-config")  # what quirq-ai's own stubs run


# Writes a one-testcase JUnit report from a step's outcome ($OUTCOME). {path} and {case} come from
# config names (schema-restricted to [a-z0-9-]), so they need no XML or shell escaping.
ONE_CASE_REPORT = """mkdir -p "$(dirname "{path}")"
if [ "$OUTCOME" = success ]; then
  body=''
else
  body="<failure message=\\"step outcome: $OUTCOME\\"/>"
fi
printf '<?xml version="1.0" encoding="UTF-8"?>\\n<testsuite name="qq" tests="1"><testcase classname="qq" name="{case}">%s</testcase></testsuite>\\n' "$body" > "{path}"
"""


# Fails a dispatched post-submit unless it was dispatched from the default branch ({branch}), so it runs
# that branch's copy of this workflow, and COMMIT is a full SHA on it. The sink skips a refused run.
BACKFILL_CHECK = """if [ "$GITHUB_REF" != "refs/heads/{branch}" ]; then
  echo "::error::dispatch backfills from {branch}, not $GITHUB_REF"; exit 1
fi
if ! [[ "$COMMIT" =~ ^[0-9a-f]{{40}}$ ]]; then
  echo "::error::commit must be a full 40-character SHA"; exit 1
fi
status=$(gh api "repos/$GITHUB_REPOSITORY/compare/{branch}...$COMMIT" --jq .status)
if [ "$status" != behind ] && [ "$status" != identical ]; then
  echo "::error::$COMMIT is not on {branch} (compare status: $status)"; exit 1
fi"""


def with_digest(text: str) -> str:
    """Put the body's sha256 on line 3, after the two header comments. The drift check strips it again."""
    lines = text.splitlines(keepends=True)
    return "".join(lines[:2]) + DIGEST + hashlib.sha256(text.encode()).hexdigest() + "\n" + "".join(lines[2:])


def sq(s: str) -> str:
    """A GitHub expression string literal."""
    return "'" + s.replace("'", "''") + "'"


def q(s: str) -> str:
    return json.dumps(s)  # a JSON string is a valid YAML double-quoted scalar


REQUIRED = "qq-required-"  # org-required copies of presubmit builders, in this repo's own .github/workflows
# Gate's pinned presubmit org rulesets (gate #13) refuse a required workflow that cancels in progress
# or has a job over gate admission max_minutes. render() emits no concurrency for the copies at all;
# validate checks the time cap.


def render(cfg: dict, required: bool = False) -> dict[str, str]:
    """Generated workflows by path. Default: the stubs delivered into product repos, keyed under
    generated/. required=True: a copy of each presubmit builder that lives in this repo's own
    .github/workflows, keyed by that path, for an org "require workflows" ruleset pinned by commit.
    GitHub runs it in the product repo, and a PR there cannot edit it (rollers audit R-2)."""
    if not CODE_HOST_RE.fullmatch(cfg["org"]["org"]["code_host"]):
        raise ConfigError("org code_host must be exactly github.com/<org>, owner in lower case; run validate first")
    if required and not is_quirq(cfg):
        return {}  # v0 applies org rulesets only in quirq-ai, so no other org gets required copies
    kinds = by_name(cfg["kinds"]["kind"])
    owner = cfg["org"]["org"]["code_host"].rstrip("/").rsplit("/", 1)[-1]
    source = config_repo(cfg)
    repos = by_name(cfg["repos"]["repo"])
    defaults = cfg["pipelines"]["defaults"]
    out = {}
    for b in cfg["pipelines"]["builder"]:
        if not b.get("generate") or (required and b["pipeline"] != "presubmit"):
            continue
        where = f"builder {b['name']!r}"
        if b.get("backend", defaults["backend"]) != "github" or b["pipeline"] not in GENERATABLE:
            raise ConfigError(f"{where}: only {sorted(GENERATABLE)} builders on the github backend can be generated today")
        repo = repos[b["repo"]]
        names = {kinds[k].get("toolchain") for k in b["kinds"]} - {None}
        if len(names) != 1:
            raise ConfigError(f"{where}: a generated job needs exactly one toolchain, got {sorted(names)}")
        tc = by_name(cfg["kinds"]["toolchain"])[names.pop()]
        if "github" not in tc:
            raise ConfigError(f"{where}: toolchain {tc['name']!r} has no [toolchain.github] provisioning")
        steps = []
        for cap in b["capabilities"]:
            ran = False
            for k in b["kinds"]:
                if cap in kinds[k]["capabilities"] and cap in kinds[k].get("interim", {}):
                    steps.append((cap, k, kinds[k]["interim"][cap]))
                    ran = True
            if not ran:
                raise ConfigError(f"{where}: no interim command for {cap!r} in kinds {b['kinds']}")
        on = []
        for t in b["triggers"]:
            if t not in GITHUB_EVENTS:
                raise ConfigError(f"{where}: trigger {t!r} has no github mapping yet")
            on.append(f"  {GITHUB_EVENTS[t]}:")
            if t in ("change", "land"):
                on.append(f"    branches: [{q(repo['default_branch'])}]")
        post = b["pipeline"] == "postsubmit"
        # V0-GAT-04: the gate job measures queue time. The required copy runs the same commands for
        # the ruleset and leaves timing and result storage to the delivered stub, so nothing is stored twice.
        timed = "queue" in b["triggers"] and not required
        job = b["name"] + ("-pinned" if required else "")
        commit = "${{ inputs.commit || github.sha }}"
        if post:
            # V0-GAR-01: the gardener backfills main commits a batched push skipped by dispatching
            # this workflow with the commit; run-name makes the run findable by that commit.
            on += ["  workflow_dispatch:", "    inputs:", "      commit:",
                   '        description: "Main commit to run post-submit on (40-hex SHA)"',
                   "        required: true", "        type: string"]
        lines = [
            f"# GENERATED by qqcfg (tools/qqcfg.py generate) from {source}. Do not edit by hand.",
            f"# Source: config/pipelines.toml builder {q(b['name'])}. The job name is the required check.",
            *([f"# Org-required copy for {owner}/{b['repo']}: a ruleset pins this file by commit and runs it there."]
              if required else []),
            f"name: {q(('qq required ' if required else 'qq ') + b['name'])}",
            *([f"run-name: {q(b['name'] + ' ' + commit)}"] if post else []),
            "on:", *on,
            "permissions:",
            "  contents: read",
            *(["  pull-requests: read  # the gate timing step reads the PR timeline"] if timed else []),
            # A concurrency group keeps only one pending run even without cancelling (a second
            # dispatch of a commit would drop its pending push run), so post-submit, which must give
            # every main commit a verdict, gets no group at all.
            # The required copy gets no group: GitHub says a ruleset workflow must not be cancelled
            # in progress, as a cancelled required run blocks the PR or queue entry until re-run.
            *(["concurrency:", f"  group: {q('qq-' + b['name'] + '-${{ github.ref }}')}", "  cancel-in-progress: true"]
              if b.get("cancel_in_progress", not post) and not required else []),
            "jobs:",
            f"  {job}:",
            *([f"    if: github.repository == {sq(owner + '/' + b['repo'])}"] if required else []),
            f"    runs-on: {q(by_name(cfg['org']['pool'])[b['pool']]['github']['runs_on'])}",
            f"    timeout-minutes: {b.get('timeout_minutes', defaults['timeout_minutes'])}",
            "    steps:",
            *(['      - name: "qq backfill commit check"', "        id: qq-backfill",
               "        if: github.event_name == 'workflow_dispatch'",
               "        env:", "          COMMIT: ${{ inputs.commit }}", "          GH_TOKEN: ${{ github.token }}",
               "        run: |", *("          " + line for line in BACKFILL_CHECK.format(
                   branch=repo["default_branch"]).splitlines())] if post else []),
            f"      - uses: {CHECKOUT}",
            # No step after this one needs the token in .git/config (gate's workflow guard).
            "        with:", "          persist-credentials: false",
            *([f"          ref: {commit}"] if post else []),
            f"      - uses: {tc['github']['uses']}",
            "        with:",
            f"          {tc['github']['version_input']}: {q(tc['pin'])}",
        ]
        if b["pipeline"] in GENERATABLE:
            lines += ['      - name: "qq drift check (generated workflows not hand-edited)"', "        run: |",
                      *("          " + line for line in drift_check(source).splitlines())]
        reports = []
        # V1-PRF-02: a presubmit of a repo with a perf.toml budget checks it right after the build,
        # inside the same job, so the budget is part of the required check. Off until pinned.
        budget = next((x for x in cfg["perf"].get("budget", []) if x["repo"] == b["repo"]), None)
        budget_uses = defaults.get("perf", {}).get("budget")
        for cap, k, cmd in steps:
            lines.append(f"      - name: {q(f'{cap} ({k})')}")
            if cap == "test" and "test_reports" not in kinds[k]:
                lines.append(f"        id: {q(f'qq-test-{k}')}")
            lines.append(f"        run: {q(cmd)}")
            if cap == "build" and budget and budget_uses and b["pipeline"] == "presubmit":
                limits = json.dumps(dict(sorted(budget["limits"].items())), separators=(", ", ": "))
                lines += [f"      - name: {q(f'size budget ({k})')}", f"        uses: {budget_uses}",
                          "        with:", f"          dist: {q(budget['dist'])}", f"          limits: {sq(limits)}"]
                budget = None   # once per job, after the first build step
        for cap, k, _ in steps:
            if cap != "test" or required:
                continue
            if "test_reports" in kinds[k]:
                reports += kinds[k]["test_reports"]
                continue
            # A test command with no JUnit output (a typecheck, say) gets a one-case report from its
            # own outcome, so the run is stored as pass or fail, not as "no results" (audit S5). A
            # cancelled or skipped test step writes nothing, so it is not counted as a test failure.
            path = f"results/qq/{k}.xml"
            reports.append(path)
            lines += [f"      - name: {q(f'qq test report ({k})')}",
                      f"        if: always() && (steps.qq-test-{k}.outcome == 'success' || steps.qq-test-{k}.outcome == 'failure')",
                      "        env:", f"          OUTCOME: ${{{{ steps.qq-test-{k}.outcome }}}}",
                      "        run: |", *("          " + line for line in ONE_CASE_REPORT.format(
                          path=path, case=f"test ({k})").splitlines())]
        if timed:
            # V0-GAT-04: queue-entry to verdict time, red verdicts included; exports nothing it can't
            # measure. Bounded and non-fatal so a slow install can't hang or fail the required check.
            lines += [f"      - uses: {defaults['timing']}", "        if: always() && github.event_name == 'merge_group'",
                      "        timeout-minutes: 3", "        continue-on-error: true"]
        if reports:
            # V0-TST-01: store this run's test results even when a test step failed. Post-submit names
            # the commit it tested, which on a backfill is not GITHUB_SHA (the branch tip there).
            # A backfill stores results only if its check passed: refused, cancelled, or cancelled before the
            # check ran (outcome skipped), it tested nothing, and the store is write-once (audit R1).
            sink_if = ("always() && (github.event_name != 'workflow_dispatch' || steps.qq-backfill.outcome == 'success')"
                       if post else "always()")
            lines += ['      - name: "qq result sink"', f"        if: {sink_if}",
                      f"        uses: {defaults['results']['sink']}",
                      "        with:", "          junit: |", *(f"            {g}" for g in dict.fromkeys(reports)),
                      *([f"          commit: {commit}", "          kind: postsubmit"] if post else [])]
        if required:
            out[f"{WORKFLOWS}/{REQUIRED}{b['name']}.yml"] = "\n".join(lines) + "\n"
        else:
            out[f"github/{b['repo']}/qq-{b['name']}.yml"] = with_digest("\n".join(lines) + "\n")
    return out


def _git(root: Path, *a: str) -> str:
    import subprocess
    try:
        return subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        raise ConfigError(f"git {' '.join(a)} in {root}: {getattr(e, 'stderr', '') or e}".strip()) from None


def generations(root: Path, repo: str, days: int) -> list[dict[str, str]]:
    """Earlier sets of repo's stubs that were current on this checkout's branch within the last days.

    A set counts while it was current, so it is the first parent's tree of each first-parent commit
    in the window that changed generated/github/<repo>/. Needs that history (fetch-depth: 0).
    """
    gen = f"generated/github/{repo}"
    out = []
    for c in _git(root, "log", "--first-parent", "--format=%H", f"--since={days} days ago", "--", gen).split():
        try:
            names = [n for n in _git(root, "ls-tree", "-z", "--name-only", f"{c}^1", f"{gen}/").split("\0") if n]
        except ConfigError:
            continue  # the first commit has no parent
        if names:
            out.append({Path(n).name: _git(root, "show", f"{c}^1:{n}") for n in names})
    return out


def pr_changes_stubs(dest: Path, base: str = "") -> bool:
    """Whether the checked-out change touches any qq-* workflow compared with base.

    base is the commit the change is tested against (the PR's or merge group's base SHA); without
    it, HEAD^1, the base side of a PR merge commit. Renames are listed as a delete and an add, so
    renaming a stub counts. If the diff can't be read, assume it does: the grace window is then
    off, which fails closed.
    """
    try:
        changed = _git(dest, "diff", "-z", "--no-renames", "--name-only", base or "HEAD^1", "HEAD",
                       "--", WORKFLOWS).split("\0")
    except ConfigError:
        return True
    return any(Path(n).name.lower().startswith("qq-") for n in changed if n)


def _check_key(name: str) -> str:
    return name.strip().casefold()  # compare check names loosely, so near-misses fail closed


def workflow_checks(text: str) -> list[str]:
    """Check names a workflow file defines: each job's `name:`, or its id when that is empty (as gate reads them)."""
    import yaml
    doc = yaml.safe_load(text) or {}
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return []
    return [str((j.get("name") if isinstance(j, dict) else None) or jid) for jid, j in jobs.items()]


def check_delivered(cfg: dict, repo: str, dest: Path, older: list[dict[str, str]] = (), warn=None) -> list[str]:
    """Compare a product repo's workflows with what infra-config generates for it (V0-CFG-02).

    The stubs must be byte-identical to what main generates. `older` holds stub sets main generated
    within the grace window: a complete older set also passes, with a warning, but callers pass it
    only when the change under test leaves the qq-* files alone (an open PR that predates a generator
    change), never when it edits them, so it cannot be used to downgrade. No other workflow may be a
    qqcfg stub, or define a check with a generated builder's name, under any job id, quoting or YAML
    style (renaming a stub does not escape the check). Returns errors.
    """
    if repo not in by_name(cfg["repos"]["repo"]):
        return []  # nothing is delivered to repos outside repos.toml, infra-config included
    prefix = f"github/{repo}/"
    want = {k[len(prefix):]: v.encode() for k, v in render(cfg).items() if k.startswith(prefix)}
    wf = dest / WORKFLOWS
    errors = []
    have = {}
    linked = (dest / ".github").is_symlink() or wf.is_symlink()
    for p in sorted(wf.glob("*")) if wf.is_dir() and not linked else []:
        if p.is_symlink():  # GitHub does not follow them either; never read through one (audit F3)
            errors.append(f"{WORKFLOWS}/{p.name}: is a symlink; workflows must be regular files")
        elif p.is_file():
            have[p.name] = p.read_bytes()
    if linked:
        errors.append(f"{WORKFLOWS}: is or sits under a symlink; it must be a regular directory")
    others = {o["file"]: o for o in by_name(cfg["repos"]["repo"])[repo].get("other_qq_workflows", [])}
    checks = {_check_key(re.sub(r"^qq-|\.yml$", "", n)) for g in (want, *older) for n in g}
    stale = next((g for g in ({n: t.encode() for n, t in g.items()} for g in older)
                  if g and all(have.get(n) == t for n, t in g.items())), None)
    if stale is not None and any(have.get(n) != t for n, t in want.items()):
        if warn:
            warn(f"{repo}'s stubs come from an earlier infra-config main; redeliver with qqcfg deliver {repo}")
        want = stale
    for name, data in sorted(want.items()):
        if name not in have:
            errors.append(f"{WORKFLOWS}/{name}: missing; deliver it with qqcfg deliver {repo}")
        elif have[name] != data:
            errors.append(f"{WORKFLOWS}/{name}: differs from infra-config; change config there and redeliver")
    for name, data in have.items():
        if name in want:
            continue
        text = data.decode(errors="replace")
        if (name.lower().startswith("qq-") and name not in others) or "GENERATED by qqcfg" in text:
            errors.append(f"{WORKFLOWS}/{name}: not generated for {repo}; remove it or redeliver")
        elif name in others and hashlib.sha256(data).hexdigest() != others[name]["sha256"]:
            errors.append(f"{WORKFLOWS}/{name}: differs from the digest repos.toml records for it; "
                          f"redeliver it from {others[name]['from']} and update repos.toml in infra-config")
        if not name.lower().endswith((".yml", ".yaml")):
            continue
        try:
            found = workflow_checks(text)
        except Exception as e:  # yaml.YAMLError; GitHub would not run it, but say so rather than guess
            errors.append(f"{WORKFLOWS}/{name}: not valid YAML ({e.__class__.__name__}); fix it so qq-drift can read it")
            continue
        for c in found:
            if _check_key(c) in checks:
                errors.append(f"{WORKFLOWS}/{name}: defines check {c!r}, which only its generated stub may define")
            elif "${{" in c:
                errors.append(f"{WORKFLOWS}/{name}: job name {c!r} is an expression; use a literal so qq-drift can check it")
    return errors


def deliver(cfg: dict, repo: str, dest: Path) -> list[str]:
    """Write repo's generated workflows into a checkout and drop stale qq-*.yml, leaving the repo's
    other_qq_workflows (another quirq tool's files) alone. Returns what changed."""
    if repo not in by_name(cfg["repos"]["repo"]):
        raise ConfigError(f"no repo {repo!r} in repos.toml")
    prefix = f"github/{repo}/"
    want = {k[len(prefix):]: v for k, v in render(cfg).items() if k.startswith(prefix)}
    wf = dest / WORKFLOWS
    if (dest / ".github").is_symlink() or wf.is_symlink():
        raise ConfigError(f"{wf}: is or sits under a symlink; refusing to write through it")
    wf.mkdir(parents=True, exist_ok=True)
    changed = []
    others = {o["file"] for o in by_name(cfg["repos"]["repo"])[repo].get("other_qq_workflows", [])}
    if any(p.is_symlink() for p in wf.glob("qq-*.yml")):
        raise ConfigError(f"{wf}: symlinked workflows; refusing to write through them")
    for p in sorted(wf.glob("qq-*.yml")):
        if p.name not in want and p.name not in others:
            p.unlink()
            changed.append(f"removed {WORKFLOWS}/{p.name}")
    for name, text in sorted(want.items()):
        p = wf / name
        if not p.exists() or p.read_text() != text:
            p.write_text(text)
            changed.append(f"wrote {WORKFLOWS}/{name}")
    return changed


def check_generated(root: Path, cfg: dict, err) -> int:
    want = render(cfg)
    gen = root / "generated"
    have = {p.relative_to(gen).as_posix(): p.read_text() for p in gen.rglob("*") if p.is_file()} if gen.exists() else {}
    for path in sorted(set(want) | set(have)):
        if path not in have:
            err(f"generated/{path}: missing; run python3 tools/qqcfg.py generate")
        elif path not in want:
            err(f"generated/{path}: no builder produces it; run python3 tools/qqcfg.py generate")
        elif have[path] != want[path]:
            err(f"generated/{path}: out of date; run python3 tools/qqcfg.py generate")
    req = render(cfg, required=True)
    wf = root / WORKFLOWS
    have = {f"{WORKFLOWS}/{p.name}": p.read_text() for p in wf.glob(REQUIRED + "*")} if wf.exists() else {}
    for path in sorted(set(req) | set(have)):
        if have.get(path) != req.get(path):
            err(f"{path}: {'missing' if path not in have else 'stale' if path not in req else 'out of date'}; "
                "run python3 tools/qqcfg.py generate")
    return len(want) + len(req)


# --- commands --------------------------------------------------------------------------------

def todos(root: Path) -> list[str]:
    found = []
    for path in sorted([*(root / "config").glob("*.toml"), *(root / "tools").glob("*.py")]):
        for n, line in enumerate(path.read_text().splitlines(), 1):
            m = TODO_RE.search(line)
            if m:
                who = m.group(1) + (f", {m.group(2)}" if m.group(2) else "")
                found.append(f"{path.relative_to(root)}:{n}: TODO({who}): {m.group(3).strip()}")
    return found


def unowned(cfg: dict) -> dict[str, list[str]]:
    """Every owners list and rotation suraj has yet to fill (V0-ORG-02). Empty lists mean done."""
    return {
        "areas": sorted(a for a, c in cfg.items() if not c["area"]["owners"]),
        "product repos": [r["name"] for r in cfg["repos"]["repo"] if not r["owners"]],
        "infra repos": [r["name"] for r in cfg["org"]["infra_repo"] if not r["owners"]],
        "rotations": [r["name"] for r in cfg["org"]["rotation"] if not r["members"]],
    }


def get(cfg: dict, area: str, key: str | None = None):
    """One area, or one dotted key in it. Arrays of tables are addressed by their `name`."""
    if area not in cfg:
        raise ConfigError(f"no area {area!r}; areas: {', '.join(sorted(cfg))}")
    value, path = cfg[area], area
    for part in key.split(".") if key else []:
        path += "." + part
        if isinstance(value, list):
            value = next((i for i in value if isinstance(i, dict) and i.get("name") == part), None)
        elif isinstance(value, dict):
            value = value.get(part)
        else:
            value = None
        if value is None:
            raise ConfigError(f"{path}: not found")
    return value


def validate(root: Path) -> tuple[list[str], list[str]]:
    """Returns (errors, report lines). No errors means the config may land."""
    errors: list[str] = []
    report: list[str] = []
    try:
        cfg = load(root)
    except ConfigError as e:
        return [str(e)], report
    report.append(f"ok    parse      {len(cfg)} files in config/")
    n = len(errors)
    check_schema(root, cfg, errors.append)
    if len(errors) > n:
        return errors, report  # cross-reference checks assume a schema-valid config
    report.append(f"ok    schema     {len(cfg)} areas against schema/")
    check_refs(root, cfg, errors.append)
    refs_ok = len(errors) == n
    if refs_ok:
        report.append("ok    refs       repos, infra repos, kinds, pools, builders, channels, signals, probes, triggers")
    n = len(errors)
    checks = check_policy(cfg, errors.append)
    if len(errors) == n:
        report.append(f"ok    policy     {checks} invariants")
    n = len(errors)
    if refs_ok:  # generation assumes every reference resolves
        try:
            files = check_generated(root, cfg, errors.append)
            if len(errors) == n:
                report.append(f"ok    generated  {files} file(s) in sync")
        except ConfigError as e:
            errors.append(f"generate: {e}")
    stubs = sorted(a for a, c in cfg.items() if c["area"]["status"] == "stub")
    report.append(f"note  status     {len(cfg) - len(stubs)} seed, {len(stubs)} stub: {', '.join(stubs)}")
    empty = {k: v for k, v in unowned(cfg).items() if v}
    if empty:
        report.append("note  owners     empty, for suraj to fill (V0-ORG-02): "
                      + "; ".join(f"{len(v)} {k} ({', '.join(v)})" for k, v in empty.items()))
    else:
        report.append("ok    owners     every area, repo and rotation has owners")
    budget = cfg["org"]["budget"]["monthly_ci_usd"]
    report.append(f"note  budget     monthly CI ceiling {'not set (V0-ORG-04)' if not budget else f'${budget:g}'}")
    found = todos(root)
    v0 = sum(TODO_RE.search(t).group(2) == "v0" for t in found)
    for path in sorted((root / "config").glob("*.toml")):
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"TODO\([^)]*\):", line) and not TODO_RE.search(line):
                errors.append(f"config/{path.name}:{n}: write TODO(suraj|expert[, vN]): text, or --todos never lists it")
    report.append(f"note  todos      {len(found)} open, {v0} needed for v0 (python3 tools/qqcfg.py validate --todos)")
    return errors, report

# --- adding and removing a product repo ------------------------------------------------------
# The one-command setup (quirq-ai/setup) onboards a repo through these two commands, so the config and
# its generated workflows come from this one generator. Both edit config/ as text, so every comment
# stays, and both check that the edited file parses to the old one with only that repo's entries
# added or removed. Then they generate and validate; on any error every file is put back as it was.

REPO_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_HEADER_RE = re.compile(r"\s*\[")
_RULE_WIDTH = 94  # the "# --- <repo> ---" section lines in pipelines.toml


def _toml_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)  # a JSON string is a valid TOML basic string


def _blocks(lines: list[str], header: str) -> list[tuple[int, int]]:
    """(start, end) line ranges of each `header` table: from its line to the next table header that
    is not one of its own sub-tables, less the comment lines that sit directly on that next header."""
    sub = header.strip("[]")
    out = []
    starts = [i for i, l in enumerate(lines) if l.strip() == header]
    for i in starts:
        end = len(lines)
        for j in range(i + 1, len(lines)):
            stripped = lines[j].strip()
            if _HEADER_RE.match(lines[j]) and not stripped.startswith((f"[{sub}.", f"[[{sub}.")):
                end = j
                break
        while end > i + 1 and lines[end - 1].lstrip().startswith("#"):
            end -= 1
        out.append((i, end))
    return out


def _block_value(lines: list[str], block: tuple[int, int], key: str):
    """`key` of the one `[[table]]` entry the block holds."""
    entry = next(iter(tomllib.loads("".join(lines[block[0]:block[1]])).values()))[0]
    return entry.get(key)


def _snapshot(root: Path) -> dict[Path, str | None]:
    """Every file add-repo or remove-repo can change, to put back on failure."""
    paths = [root / "config" / "repos.toml", root / "config" / "pipelines.toml"]
    gen, wf = root / "generated", root / WORKFLOWS
    paths += [p for p in gen.rglob("*") if p.is_file()] if gen.exists() else []
    paths += list(wf.glob(REQUIRED + "*")) if wf.exists() else []
    return {p: p.read_text() for p in paths}


def _restore(root: Path, snap: dict[Path, str | None]) -> None:
    gen, wf = root / "generated", root / WORKFLOWS
    now = ([p for p in gen.rglob("*") if p.is_file()] if gen.exists() else []) + (list(wf.glob(REQUIRED + "*")) if wf.exists() else [])
    for p in now:
        if p not in snap:
            p.unlink()
    for p, text in snap.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _same_but(before: str, after: str, table: str, keep, want: int) -> None:
    """after must parse to before with only the entries `keep` rejects changed, and hold `want` of them."""
    old, new = tomllib.loads(before), tomllib.loads(after)
    strip = lambda d: {**d, table: [e for e in d.get(table, []) if keep(e)]}
    if strip(old) != strip(new):
        raise ConfigError(f"refusing an edit that would change more than the repo's own [[{table}]] entries")
    got = sum(not keep(e) for e in new.get(table, []))
    if got != want:
        raise ConfigError(f"the edit left {got} of the repo's [[{table}]] entries, not {want}")


def _commit(root: Path, edits: dict[Path, str]) -> list[str]:
    """Write the edited config, generate, validate. On an error put every file back and raise."""
    snap = _snapshot(root)
    try:
        for p, text in edits.items():
            p.write_text(text)
        written = write_generated(root, load(root))
        errors, _ = validate(root)
        if errors:
            raise ConfigError("validate failed, nothing changed:\n  " + "\n  ".join(errors))
    except BaseException:
        _restore(root, snap)
        raise
    return [p.relative_to(root).as_posix() for p in edits] + written


def add_repo(root: Path, name: str, kinds: list[str], description: str) -> list[str]:
    """A public product repo on its default branch main, outside the canary (channels = []), with a
    blocking presubmit (change and queue) and a post-submit builder for its kinds."""
    if not REPO_NAME_RE.fullmatch(name) or name.lower().endswith(".git"):
        raise ConfigError(f"{name!r} is not a GitHub repo name")
    cfg = load(root)
    taken = {r["name"].lower() for r in cfg["repos"]["repo"]} | {r["name"].lower() for r in cfg["org"]["infra_repo"]}
    if name.lower() in taken:
        raise ConfigError(f"{name} is already in repos.toml or org.toml")
    known = [k["name"] for k in cfg["kinds"]["kind"]]
    kinds = list(dict.fromkeys(kinds))
    if not kinds or any(k not in known for k in kinds):
        raise ConfigError(f"kinds must be some of {known}, got {kinds}")
    description = " ".join(description.split())
    if not description:
        raise ConfigError("a repo needs a one-line description")
    taken_builders = {b["name"] for b in cfg["pipelines"]["builder"]}
    for b in (f"{name}-presubmit", f"{name}-postsubmit"):
        if b in taken_builders:
            raise ConfigError(f"pipelines.toml already has a builder {b}")
    source = f"{cfg['org']['org']['code_host'].lower()}/{name}"
    kind_list = "[" + ", ".join(_toml_str(k) for k in kinds) + "]"

    repos_path, pipes_path = root / "config" / "repos.toml", root / "config" / "pipelines.toml"
    repos_text, pipes_text = repos_path.read_text(), pipes_path.read_text()
    new_repos = repos_text.rstrip("\n") + "\n" + f"""
[[repo]]
name = {_toml_str(name)}
source = {_toml_str(source)}
description = {_toml_str(description)}
visibility = "public"
default_branch = "main"
kinds = {kind_list}
manifest = "infra/repo.toml"
channels = []            # not in the canary; added with qqcfg add-repo
owners = []              # suraj fills in
"""
    rule = f"# --- {name} "
    new_pipes = pipes_text.rstrip("\n") + "\n\n" + rule + "-" * max(3, _RULE_WIDTH - len(rule)) + "\n" + f"""
[[builder]]
name = {_toml_str(name + "-presubmit")}
repo = {_toml_str(name)}
pipeline = "presubmit"
triggers = ["change", "queue"]
kinds = {kind_list}
capabilities = ["fetch", "build", "test"]
pool = "untrusted"
blocking = true
generate = true

[[builder]]
name = {_toml_str(name + "-postsubmit")}
repo = {_toml_str(name)}
pipeline = "postsubmit"
triggers = ["land"]
kinds = {kind_list}
capabilities = ["fetch", "build", "test"]
pool = "trusted"
cancel_in_progress = false
generate = true
"""
    _same_but(repos_text, new_repos, "repo", lambda r: r["name"] != name, 1)
    _same_but(pipes_text, new_pipes, "builder", lambda b: b["repo"] != name, 2)
    return _commit(root, {repos_path: new_repos, pipes_path: new_pipes})


def _uses(value, name: str) -> bool:
    if isinstance(value, str):
        return value == name
    if isinstance(value, list):
        return any(_uses(v, name) for v in value)
    if isinstance(value, dict):
        return any(_uses(v, name) for v in value.values())
    return False


def remove_repo(root: Path, name: str) -> list[str]:
    """Take a product repo out of repos.toml and its builders out of pipelines.toml. Refused while
    another area still names it, so nothing is left pointing at a repo that is gone."""
    cfg = load(root)
    if name not in by_name(cfg["repos"]["repo"]):
        raise ConfigError(f"{name} is not a product repo in repos.toml")
    users = sorted(f"config/{area}.toml" for area, data in cfg.items()
                   if area not in ("repos", "pipelines") and _uses(data, name))
    if users:
        raise ConfigError(f"{name} is still named in {', '.join(users)}: take it out there first")

    repos_path, pipes_path = root / "config" / "repos.toml", root / "config" / "pipelines.toml"
    repos_text, pipes_text = repos_path.read_text(), pipes_path.read_text()
    lines = repos_text.splitlines(keepends=True)
    mine = [b for b in _blocks(lines, "[[repo]]") if _block_value(lines, b, "name") == name]
    new_repos = _cut(lines, mine)

    lines = pipes_text.splitlines(keepends=True)
    mine = [b for b in _blocks(lines, "[[builder]]") if _block_value(lines, b, "repo") == name]
    rule = next((i for i, l in enumerate(lines) if re.fullmatch(rf"# --- {re.escape(name)} -+\n?", l)), None)
    if rule is not None and mine:
        nxt = next((i for i in range(rule + 1, len(lines)) if lines[i].startswith("# --- ")), len(lines))
        inside = [b for b in _blocks(lines, "[[builder]]") if rule < b[0] < nxt]
        if inside and inside == mine:  # the section holds exactly this repo's builders: drop it whole
            mine = [(rule, max(nxt, mine[-1][1]))]
    new_pipes = _cut(lines, mine)

    _same_but(repos_text, new_repos, "repo", lambda r: r["name"] != name, 0)
    _same_but(pipes_text, new_pipes, "builder", lambda b: b["repo"] != name, 0)
    return _commit(root, {repos_path: new_repos, pipes_path: new_pipes})


def _cut(lines: list[str], ranges: list[tuple[int, int]]) -> str:
    """Drop the line ranges, and the blank line before each, so no run of blank lines is left."""
    drop = set()
    for start, end in ranges:
        drop.update(range(start, end))
        # One blank line goes with the block: its own last line, or else the one before it.
        if start > 0 and not lines[start - 1].strip() and lines[end - 1].strip():
            drop.add(start - 1)
    kept = [l for i, l in enumerate(lines) if i not in drop]
    return "".join(kept).rstrip("\n") + "\n"


def write_generated(root: Path, cfg: dict) -> list[str]:
    """Rewrite generated/ and this repo's org-required workflow copies from cfg. Returns what it wrote."""
    gen = root / "generated"
    want, req = render(cfg), render(cfg, required=True)
    for p in sorted(gen.rglob("*"), reverse=True) if gen.exists() else []:
        if p.is_file() and p.relative_to(gen).as_posix() not in want:
            p.unlink()
        elif p.is_dir() and not any(p.iterdir()):
            p.rmdir()
    written = []
    for rel, text in want.items():
        (gen / rel).parent.mkdir(parents=True, exist_ok=True)
        (gen / rel).write_text(text)
        written.append(f"generated/{rel}")
    wf = root / WORKFLOWS
    for p in wf.glob(REQUIRED + "*") if wf.exists() else []:
        if f"{WORKFLOWS}/{p.name}" not in req:
            p.unlink()
    for rel, text in req.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
        written.append(rel)
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="qqcfg", description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["validate", "generate", "get", "deliver", "check-delivered", "add-repo", "remove-repo"])
    ap.add_argument("target", nargs="?", help="get: the area, e.g. org; deliver, check-delivered, add-repo, remove-repo: the product repo")
    ap.add_argument("detail", nargs="?", help="get: a dotted key, e.g. budget.monthly_ci_usd; deliver, check-delivered: path to that repo's checkout")
    ap.add_argument("--root", type=Path, default=ROOT, help="where config/ and generated/ live (default: this checkout)")
    ap.add_argument("--todos", action="store_true", help="validate: also list open TODOs")
    ap.add_argument("--kind", action="append", default=[], help="add-repo: a kind from kinds.toml (repeat for more)")
    ap.add_argument("--description", default="", help="add-repo: one line on what the repo is")
    ap.add_argument("--base", help="check-delivered: the PR's base branch; other branches than the default pass")
    ap.add_argument("--base-sha", help="check-delivered: the commit DIR's change is tested against (default HEAD^1)")
    ap.add_argument("--history", action="store_true",
                    help="check-delivered: when DIR's commit leaves qq-* files alone, also accept stubs main "
                         "generated within drift_grace_days (needs git history in both checkouts)")
    args = ap.parse_args(argv)

    if args.command == "get":
        if not args.target:
            ap.error("get needs an AREA")
        try:
            print(json.dumps(get(load(args.root), args.target, args.detail), indent=2, sort_keys=True))
        except ConfigError as e:
            print(f"qqcfg get: {e}", file=sys.stderr)
            return 1
        return 0

    if args.command == "check-delivered":
        if not (args.target and args.detail):
            ap.error("check-delivered needs REPO and DIR")
        cfg = load(args.root)
        repo = by_name(cfg["repos"]["repo"]).get(args.target)
        if repo is None:
            print(f"PASS: nothing is delivered to {args.target}")
            return 0
        base = (args.base or "").removeprefix("refs/heads/")
        if base and base != repo["default_branch"]:
            print(f"PASS: stubs are delivered to {repo['default_branch']}, not {base}")
            return 0
        older = []
        if args.history:
            if pr_changes_stubs(Path(args.detail), args.base_sha or ""):
                print("::notice::this change edits qq-* workflows, so only main's current stubs are accepted")
            else:
                try:
                    older = generations(args.root, args.target, cfg["pipelines"]["defaults"]["drift_grace_days"])
                except ConfigError as e:
                    print(f"::warning::grace window unavailable, checking against main only: {e}")
        try:
            errors = check_delivered(cfg, args.target, Path(args.detail), older, warn=lambda w: print(f"::warning::{w}"))
        except ConfigError as e:
            errors = [f"config: {e}"]
        for e in errors:
            print(f"::error::{e}")
        print(f"FAIL ({len(errors)})" if errors else f"PASS: {args.target}'s generated workflows match infra-config")
        return 1 if errors else 0

    if args.command == "deliver":
        if not (args.target and args.detail):
            ap.error("deliver needs REPO and DIR")
        try:
            changed = deliver(load(args.root), args.target, Path(args.detail))
        except ConfigError as e:
            print(f"qqcfg deliver: {e}", file=sys.stderr)
            return 1
        print("\n".join(changed) or "already up to date")
        return 0

    if args.command in ("add-repo", "remove-repo"):
        if not args.target:
            ap.error(f"{args.command} needs REPO")
        if args.command == "remove-repo" and (args.kind or args.description):
            ap.error("remove-repo takes only REPO")
        try:
            if args.command == "add-repo":
                changed = add_repo(args.root, args.target, args.kind, args.description)
            else:
                changed = remove_repo(args.root, args.target)
        except ConfigError as e:
            print(f"qqcfg {args.command}: {e}", file=sys.stderr)
            return 1
        for rel in changed:
            print(f"wrote {rel}")
        print("PASS: validate")
        # What this command does not do: the steps after it, in their own repos.
        print(f"next: qqcfg deliver {args.target} <checkout> for its workflows; gate settings/github.toml and its"
              " infra-config pin; and release's lkgr moves an lkgr branch in every repo repos.toml lists"
              if args.command == "add-repo" else
              f"next: gate settings/github.toml drops {args.target} at a pin past this change; the repo keeps its"
              " delivered qq-*.yml files and its rulesets until they are removed there")
        return 0

    if args.command == "generate":
        cfg = load(args.root)
        if args.root.resolve() == ROOT and not is_quirq(cfg):
            print(f"qqcfg generate: this checkout's code_host must be {QUIRQ_HOST!r}; "
                  "generate a user org's qq-config with --root", file=sys.stderr)
            return 1
        try:
            written = write_generated(args.root, cfg)
        except ConfigError as e:
            print(f"qqcfg generate: {e}", file=sys.stderr)
            return 1
        for rel in written:
            print(f"wrote {rel}")
        return 0

    errors, report = validate(args.root)
    print("qqcfg validate")
    for line in report:
        print("  " + line)
    if args.todos:
        print("open TODOs:")
        for t in todos(args.root):
            print("  " + t)
    if errors:
        for e in errors:
            print("  ERROR " + e)
        print(f"FAIL ({len(errors)} error{'s' if len(errors) != 1 else ''})")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
