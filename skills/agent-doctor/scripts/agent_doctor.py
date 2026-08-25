#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml", "json5", "python-frontmatter"]
# ///
"""agent-doctor — keep agent tool-lists correct as plugins install and MCP servers change.

Intent lives in `assignments.yaml` (agent -> tool GROUPS), kept in the STORE separate from the
agent files so a plugin update can't wipe it. A `*.toolsets.jsonc` defines groups (the name
encodes a human-facing tier: read_/write_/write_*_safe/write_*_delete) and `~presets` compose
them. `assign` expands each agent's groups to leaf tool IDs (BFS) and writes them into `tools:`
— but ONLY if every expanded leaf is structurally valid. A dangling/typo'd group reference is a
HARD ERROR and is never written (we fix the config, not hide it).

STORE (a git repo; default ~/.copilot/agent-doctor):
  toolsets.toolsets.jsonc     canonical toolset (also deployed to VS Code prompts/)
  assignments.yaml            agent -> [groups]
  agent-states/<agent>.json   committed drift baseline + restore source (sorted, one-per-line)
Writes to the store are auto-committed.

Commands:
  assign    Reconcile agents to assignments. Preview by default; --write to apply + commit.
  check     Drift: compare each agent's current tools: to its committed state. Read-only.
  restore   Write an agent's committed state back into its file (undo). --write to apply.
  save      Snapshot current agent tools: into the state baseline and commit.
  get       Print an agent's frontmatter as JSON.
  find      Diagnose a tool issue: locate a tool/capability, show which groups provide it and
            which agents have it; with --agent, suggest the assignments.yaml fix.

Leaf validity (after expansion, corroborated against the registry, NOT just "contains /"):
  - a known builtin, or a leaf the registry/`_new_tools` positively lists  -> OK
  - a bare non-builtin token (dangling/typo'd group ref)                    -> HARD ERROR
  - `server/tool` whose SERVER is in the registry but the tool isn't (typo) -> HARD ERROR
  - `server/tool` whose server the registry doesn't know (harness varies)   -> advisory only
`_new_tools` is a MANUAL convention group: to admit a genuinely new tool, add it there yourself.
Nothing is ever auto-added (no --write side effect) — that would make a typo silently stop erroring.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import deque
from pathlib import Path

import frontmatter
import json5
import yaml

DEFAULT_STORE = Path.home() / ".copilot" / "agent-doctor"


# ── frontmatter round-trip (python-frontmatter parse; compact tools: via FlowList) ──

class FlowList(list):
    """Rendered in YAML flow style: [a, b, c]."""


yaml.SafeDumper.add_representer(
    FlowList, lambda d, data: d.represent_sequence("tag:yaml.org,2002:seq", data, flow_style=True)
)


def read_agent(path: Path) -> frontmatter.Post:
    return frontmatter.loads(path.read_text(encoding="utf-8"))


def agent_tools(post: frontmatter.Post) -> set[str]:
    return set(post.get("tools") or [])


def render_agent(post: frontmatter.Post, tools: list[str]) -> str:
    """Serialize the agent to the exact text write_agent would write (sorted compact tools:).
    Split out so callers can diff the proposed file WITHOUT touching disk."""
    post.metadata["tools"] = FlowList(sorted(set(tools)))
    if isinstance(post.metadata.get("agents"), list):
        post.metadata["agents"] = FlowList(post.metadata["agents"])  # keep order; render compact
    text = frontmatter.dumps(post, Dumper=yaml.SafeDumper, sort_keys=False,
                             allow_unicode=True, width=10**9)
    return text.rstrip("\n") + "\n"


def write_agent(path: Path, post: frontmatter.Post, tools: list[str]) -> None:
    """Write the agent back with a sorted, compact `tools:`/`agents:` flow list and the body
    untouched. We reuse python-frontmatter's serializer (robust body/newline handling) but pass
    Dumper=yaml.SafeDumper explicitly so our FlowList representer applies — frontmatter defaults
    to CSafeDumper, which our global registration does NOT patch."""
    path.write_text(render_agent(post, tools), encoding="utf-8")


def tools_diff(current: set[str], expected: set[str], path: Path, indent: str = "  ") -> list[str]:
    """git diff-style, one tool per line (sorted): unchanged tools are context, `-` dropped,
    `+` added — scannable at a glance, unlike a single flow-line diff."""
    import difflib
    cur = sorted(current)
    exp = sorted(expected)
    out = difflib.unified_diff(cur, exp, fromfile=f"a/{path}", tofile=f"b/{path}",
                               lineterm="", n=1000)
    return [indent + l for l in out]


def verify_written(path: Path, expected: list[str]) -> tuple[bool, str]:
    """Post-write gate: re-read the file and confirm it (a) still parses as frontmatter and
    (b) its tool set equals what we intended. Any drift aborts the caller."""
    try:
        post = read_agent(path)
    except Exception as e:  # malformed frontmatter after our own write
        return False, f"re-parse failed: {e}"
    if agent_tools(post) != set(expected):
        return False, "written tools != expected"
    return True, "ok"


# ── toolsets + expansion ────────────────────────────────────────────────────

def load_toolsets(path: Path) -> dict:
    """Parse a *.toolsets.jsonc (json5 handles // and /* */ comments + trailing commas)."""
    return json5.loads(path.read_text(encoding="utf-8"))


def expand(toolsets: dict, start_keys: list[str], registry: dict) -> tuple[list[str], list[str]]:
    """BFS over group references, resolving to CONCRETE leaf tool IDs.
      - a defined toolset group          -> recurse
      - a bare builtin group (registry)  -> its concrete leaves
      - 'server/*'                        -> registry.servers[server] (else UNRESOLVED)
      - anything else                     -> a leaf
    Returns (ordered deduped leaves, unresolved-wildcard refs). Cycle-guarded (groups AND
    builtins) — a self- or mutually-referential builtin resolves once, then falls through to a
    leaf instead of looping forever."""
    builtins = registry.get("builtins", {})
    servers = registry.get("servers", {})
    seen_sets: set[str] = set()
    seen_builtins: set[str] = set()
    seen_leaves: set[str] = set()
    leaves: list[str] = []
    unresolved: list[str] = []
    queue = deque(start_keys)
    while queue:
        item = queue.popleft()
        if item in toolsets:
            if item in seen_sets:
                continue
            seen_sets.add(item)
            queue.extend(toolsets[item].get("tools", []))
        elif item in builtins and item not in seen_builtins:
            seen_builtins.add(item)
            queue.extend(builtins[item])
        elif item.endswith("/*"):
            srv = item[:-2]
            if srv in servers:
                queue.extend(servers[srv])
            elif item not in seen_leaves:
                seen_leaves.add(item)
                unresolved.append(item)
        elif item not in seen_leaves:
            seen_leaves.add(item)
            leaves.append(item)
    return leaves, unresolved


# ── defaults (builtins allow-list + tombstones) ──────────────────────────────

def load_defaults(defaults_dir: Path) -> tuple[set[str], dict]:
    builtins: set[str] = set()
    tombstones: dict = {}
    b = defaults_dir / "builtins.yaml"
    if b.exists():
        data = yaml.safe_load(b.read_text(encoding="utf-8")) or {}
        builtins = set(data.get("vscode_bare_groups", [])) | set(data.get("copilot_bare_groups", []))
    t = defaults_dir / "tombstones.yaml"
    if t.exists():
        data = yaml.safe_load(t.read_text(encoding="utf-8")) or {}
        tomb = data.get("tombstones", {})
        tombstones = tomb if isinstance(tomb, dict) else {k: "" for k in (tomb or [])}
    return builtins, tombstones


def load_registry(defaults_dir: Path) -> dict:
    """Concrete tool members for wildcard/bare-group expansion (registry.yaml)."""
    r = defaults_dir / "registry.yaml"
    if not r.exists():
        return {"builtins": {}, "servers": {}}
    data = yaml.safe_load(r.read_text(encoding="utf-8")) or {}
    return {"builtins": data.get("builtins", {}) or {}, "servers": data.get("servers", {}) or {}}


def known_leaf_universe(toolsets: dict, registry: dict, known_builtins: set[str]) -> set[str]:
    """Concrete leaves we can positively vouch for: known builtins, everything the registry
    lists (builtin + server members), and whatever a human has parked in the `_new_tools`
    convention group. A leaf outside this set is either a typo or a genuinely-new tool that
    must be added to `_new_tools` by hand — we never auto-admit it."""
    universe: set[str] = set(known_builtins)
    for members in registry.get("builtins", {}).values():
        universe |= set(members)
    for members in registry.get("servers", {}).values():
        universe |= set(members)
    if "_new_tools" in toolsets:
        new_leaves, _ = expand(toolsets, ["_new_tools"], registry)
        universe |= set(new_leaves)
    return universe


def classify_leaf(leaf: str, registry: dict, universe: set[str]) -> str:
    """Grade an expanded leaf against the known universe. Returns:
      'ok'           — a builtin / registry / `_new_tools` leaf we can vouch for.
      'error'        — HARD FAIL: a bare token that is not a builtin (a dangling/typo'd group
                       ref), OR a `server/tool` whose server IS in the registry but the tool
                       is not (a typo). Fix the ref or add it to `_new_tools`.
      'unverifiable' — a `server/tool` whose server the registry doesn't know at all; tools
                       vary by harness, so we can't confirm or deny it — advisory only."""
    if leaf in universe:
        return "ok"
    if "/" not in leaf:
        return "error"
    srv = leaf.split("/", 1)[0]
    if srv in registry.get("servers", {}):
        return "error"
    return "unverifiable"


# ── assignment pre-validation ────────────────────────────────────────────────

def validate_assignments(assignments: dict, toolsets: dict, known_builtins: set[str]) -> list[str]:
    """Structural checks BEFORE expansion. Each agent -> a list; each entry is a defined group,
    a known builtin, or a raw `server/tool` leaf. Assignments are groups-FIRST, not groups-only,
    so raw leaves are legal here — anything else (a bare, slash-less, non-builtin token) is a
    typo/dangling ref and errors."""
    errs: list[str] = []
    if not isinstance(assignments, dict):
        return ["assignments.yaml must be a mapping of agent -> [groups]"]
    for agent, groups in assignments.items():
        if not isinstance(groups, list):
            errs.append(f"{agent}: assignment must be a LIST, got {type(groups).__name__} "
                        f"(did you write `{agent}: {groups}` instead of a list?)")
            continue
        for g in groups:
            if not isinstance(g, str):
                errs.append(f"{agent}: non-string entry {g!r}")
            elif g in toolsets or "/" in g or g in known_builtins:
                continue
            else:
                errs.append(f"{agent}: '{g}' is not a defined group, builtin, or leaf (typo?)")
    return errs


# ── git ──────────────────────────────────────────────────────────────────────

def git(store: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(store), *args], capture_output=True, text=True)


def commit_store(store: Path, message: str) -> tuple[str, bool]:
    if not (store / ".git").exists():
        git(store, "init", "-q")
        # Ensure the self-contained store can commit even without a global git identity.
        if not git(store, "config", "user.email").stdout.strip():
            git(store, "config", "user.email", "agent-doctor@localhost")
        if not git(store, "config", "user.name").stdout.strip():
            git(store, "config", "user.name", "agent-doctor")
    git(store, "add", "-A")
    status = git(store, "status", "--porcelain")
    if not status.stdout.strip():
        return "store: nothing to commit", True
    r = git(store, "commit", "-q", "-m", message)
    if r.returncode == 0:
        return "store: committed", True
    return f"store: commit failed ({r.stderr.strip()})", False


# ── diff helper ──────────────────────────────────────────────────────────────

def diff_line(label: str, expected: set[str], current: set[str]) -> tuple[list[str], list[str]]:
    return sorted(expected - current), sorted(current - expected)


def cover_groups(need: set[str], group_leaves: dict[str, set[str]]) -> list[str]:
    """Greedy set-cover: fewest groups that grant everything in `need`. Leaf groups
    preferred over ~presets, then higher coverage, then smaller total size."""
    remaining = set(need)
    chosen: list[str] = []
    while remaining:
        candidates = [(g, lv) for g, lv in group_leaves.items() if lv & remaining]
        if not candidates:
            break
        best_g, best_leaves = sorted(
            candidates,
            key=lambda kv: (kv[0].startswith("~"), -len(kv[1] & remaining), len(kv[1])),
        )[0]
        chosen.append(best_g)
        remaining -= best_leaves & remaining
    return chosen


def by_server(items: list[str]) -> dict[str, list[str]]:
    """Group tool IDs by server prefix (before '/'); bare builtins under '(builtin)'."""
    groups: dict[str, list[str]] = {}
    for it in items:
        srv, _, leaf = it.partition("/")
        if not leaf:
            srv, leaf = "(builtin)", it
        groups.setdefault(srv, []).append(leaf)
    return groups


def render_delta(added: list[str], removed: list[str], indent: str = "    ") -> list[str]:
    """Human-readable grouped diff: one line per server, listing the leaf names."""
    lines: list[str] = []
    for sign, items in (("+", added), ("-", removed)):
        if not items:
            continue
        groups = by_server(items)
        for srv in sorted(groups):
            names = ", ".join(sorted(groups[srv]))
            lines.append(f"{indent}{sign} {srv} ({len(groups[srv])}): {names}")
    return lines


def by_server_set(tools) -> dict[str, set[str]]:
    d: dict[str, set[str]] = {}
    for t in tools:
        srv = t.split("/", 1)[0] if "/" in t else "(builtin)"
        d.setdefault(srv, set()).add(t)
    return d


def render_by_server(current: set[str], expected: set[str], indent: str = "  ") -> list[str]:
    """Per-server view: only servers that changed, showing count now→proposed + leaf +/-."""
    cur, exp = by_server_set(current), by_server_set(expected)
    lines: list[str] = []
    for srv in sorted(set(cur) | set(exp)):
        c, e = cur.get(srv, set()), exp.get(srv, set())
        if c == e:
            continue
        added = sorted(x.split("/", 1)[-1] for x in e - c)
        removed = sorted(x.split("/", 1)[-1] for x in c - e)
        seg = f"{indent}{srv:<26} {len(c):>3} → {len(e):<3}"
        if added:
            seg += "  +" + ",".join(added)
        if removed:
            seg += "  -" + ",".join(removed)
        lines.append(seg)
    return lines


# ── commands ──────────────────────────────────────────────────────────────────

def resolve_paths(args):
    store = Path(args.store).expanduser()
    ts = getattr(args, "toolsets", None)
    asg = getattr(args, "assignments", None)
    dfl = getattr(args, "defaults", None)
    toolsets_path = Path(ts).expanduser() if ts else store / "toolsets.toolsets.jsonc"
    assignments_path = Path(asg).expanduser() if asg else store / "assignments.yaml"
    defaults_dir = Path(dfl).expanduser() if dfl else store / "defaults"
    states_dir = store / "agent-states"
    return store, toolsets_path, assignments_path, defaults_dir, states_dir


def state_path(states_dir: Path, agent: str) -> Path:
    return states_dir / f"{agent}.json"


def save_state(states_dir: Path, agent: str, tools: list[str], assignment=None) -> None:
    states_dir.mkdir(parents=True, exist_ok=True)
    payload = {"name": agent, "tools": sorted(set(tools))}
    if assignment is not None:
        payload["assignment"] = list(assignment)
    state_path(states_dir, agent).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                                             encoding="utf-8")


def load_state(states_dir: Path, agent: str) -> dict | None:
    p = state_path(states_dir, agent)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def cmd_get(args) -> int:
    post = read_agent(Path(args.agent))
    print(json.dumps(post.metadata, indent=2, ensure_ascii=False))
    return 0


def cmd_assign(args) -> int:
    store, toolsets_path, assignments_path, defaults_dir, states_dir = resolve_paths(args)
    for label, pth in (("toolsets", toolsets_path), ("assignments", assignments_path)):
        if not pth.exists():
            print(f"✗ {label} file not found: {pth}")
            return 2
    toolsets = load_toolsets(toolsets_path)
    assignments = yaml.safe_load(assignments_path.read_text(encoding="utf-8")) or {}
    known_builtins, tombstones = load_defaults(defaults_dir)
    registry = load_registry(defaults_dir)
    agents_dir = Path(args.agents_dir)

    # 1) pre-validate assignments structurally
    errs = validate_assignments(assignments, toolsets, known_builtins)
    if errs:
        print("ASSIGNMENT ERRORS (fix before running):")
        for e in errs:
            print(f"  ✗ {e}")
        return 2

    only = set(args.agents) if args.agents else None
    targets = [a for a in assignments if not only or a in only]

    # 1b) pre-validate agent KEYS → files: every assigned agent must have a file up front,
    # so we fail fast on a missing/renamed agent instead of part-way through the run.
    missing_files = [a for a in targets if not (agents_dir / f"{a}.agent.md").exists()]
    if missing_files:
        print("MISSING AGENT FILES (fix before running):")
        for a in missing_files:
            print(f"  ✗ {a}: no agent file at {agents_dir / f'{a}.agent.md'}")
        return 2

    universe = known_leaf_universe(toolsets, registry, known_builtins)
    plans, hard_errors, advisories = [], [], []
    for agent in targets:
        groups = assignments[agent]
        agent_path = agents_dir / f"{agent}.agent.md"
        leaves, unresolved = expand(toolsets, list(groups), registry)
        if unresolved:
            hard_errors.append(f"{agent}: unresolvable wildcard(s) (not in registry): {unresolved}")
        bad = [l for l in leaves if classify_leaf(l, registry, universe) == "error"]
        if bad:
            hard_errors.append(f"{agent}: unknown leaf/group ref(s) — fix the ref or add to "
                               f"the _new_tools group: {bad}")
        for l in leaves:
            if classify_leaf(l, registry, universe) == "unverifiable":
                advisories.append(f"{agent}: '{l}' — server not in registry; can't verify "
                                  "(tools vary by harness)")
        for d in [l for l in leaves if l in tombstones]:
            advisories.append(f"{agent}: tombstoned tool '{d}' — {tombstones[d]}")
        post = read_agent(agent_path)
        current = agent_tools(post)
        state = load_state(states_dir, agent)
        baseline = set(state["tools"]) if state and "tools" in state else None
        plans.append((agent, agent_path, post, leaves, current, baseline))

    # 2) report plan, grouped by server (changed servers only)
    show_diff = getattr(args, "diff", False)
    for agent, _p, _post, leaves, current, baseline in plans:
        expected = set(leaves)
        rows = render_by_server(current, expected)
        groups_str = ", ".join(assignments[agent])
        if rows:
            print(f"{agent}: {len(expected)} tools (was {len(current)})   [{groups_str}]")
            for r in rows:
                print(r)
            if show_diff:
                for line in tools_diff(current, expected, _p, indent="    "):
                    print(line)
        else:
            print(f"{agent}: no change ({len(expected)} tools)   [{groups_str}]")
        # three-way note: current file vs committed baseline (independent of the proposed write)
        if baseline is not None and current != baseline:
            b_add, b_rem = diff_line(agent, current, baseline)
            print(f"  ⚠ file already drifted from committed baseline (+{len(b_add)}/-{len(b_rem)}); "
                  "--write will overwrite that drift:")
            for line in render_delta(b_add, b_rem, indent="      "):
                print(line)
    for a in advisories:
        print(f"  ⚠ {a}")

    # 3) hard errors block the write entirely — no partial application
    if hard_errors:
        print("\nHARD ERRORS — nothing written:")
        for e in hard_errors:
            print(f"  ✗ {e}")
        return 2

    if not args.write:
        print("\npreview only — rerun with --write to apply")
        return 0

    # 4) write + post-verify (parses + tools match) + save state
    for agent, agent_path, post, leaves, _current, _baseline in plans:
        write_agent(agent_path, post, leaves)
        ok_v, why = verify_written(agent_path, leaves)
        if not ok_v:
            print(f"  ✗ {agent}: POST-VERIFY FAILED ({why}); aborting")
            return 3
        save_state(states_dir, agent, leaves, assignment=assignments[agent])
    msg, ok = commit_store(store, f"assign: {len(plans)} agent(s)")
    print("\n" + msg)
    return 0 if ok else 4


def cmd_check(args) -> int:
    store, _t, _a, _d, states_dir = resolve_paths(args)
    agents_dir = Path(args.agents_dir)
    if not states_dir.exists():
        print("no committed states yet — run `save` or `assign --write` to establish a baseline")
        return 0
    drift = 0
    for sp in sorted(states_dir.glob("*.json")):
        agent = sp.stem
        state = json.loads(sp.read_text(encoding="utf-8"))
        baseline = set(state.get("tools", []))
        agent_path = agents_dir / f"{agent}.agent.md"
        if not agent_path.exists():
            print(f"{agent}: MISSING agent file (state exists)")
            drift += 1
            continue
        current = agent_tools(read_agent(agent_path))
        added, removed = diff_line(agent, current, baseline)  # current vs baseline
        if added or removed:
            drift += 1
            print(f"{agent}: DRIFT +{len(added)} / -{len(removed)} vs baseline")
            for line in render_delta(added, removed):
                print(line)
            if getattr(args, "diff", False):
                for line in tools_diff(baseline, current, agent_path, indent="    "):
                    print(line)
        else:
            print(f"{agent}: clean")
    print(f"\n{drift} agent(s) drifted")
    return 1 if drift else 0


def cmd_restore(args) -> int:
    store, _t, _a, _d, states_dir = resolve_paths(args)
    agents_dir = Path(args.agents_dir)
    agent = args.agent
    state = load_state(states_dir, agent)
    if state is None:
        print(f"{agent}: no committed state to restore from")
        return 2
    agent_path = agents_dir / f"{agent}.agent.md"
    if not agent_path.exists():
        print(f"{agent}: no agent file at {agent_path}")
        return 2
    post = read_agent(agent_path)
    baseline = state.get("tools", [])
    current = agent_tools(post)
    added, removed = diff_line(agent, set(baseline), current)
    print(f"restore {agent}: +{len(added)} / -{len(removed)}")
    for line in render_delta(added, removed):
        print(line)
    if getattr(args, "diff", False) and (added or removed):
        for line in tools_diff(current, set(baseline), agent_path, indent="    "):
            print(line)
    if not (added or removed):
        print("  already matches baseline; nothing to do")
        return 0
    if not args.write:
        print("\npreview only — rerun with --write to restore")
        return 0
    write_agent(agent_path, post, baseline)
    ok_v, why = verify_written(agent_path, baseline)
    if not ok_v:
        print(f"  ✗ {agent}: POST-VERIFY FAILED ({why})")
        return 3
    print("restored")
    return 0


def cmd_save(args) -> int:
    store, _t, assignments_path, _d, states_dir = resolve_paths(args)
    agents_dir = Path(args.agents_dir)
    assignments = {}
    if assignments_path.exists():
        assignments = yaml.safe_load(assignments_path.read_text(encoding="utf-8")) or {}
    if args.all:
        agents = [p.stem.replace(".agent", "") for p in agents_dir.glob("*.agent.md")]
    else:
        agents = [args.agent]
    saved = 0
    for agent in agents:
        agent_path = agents_dir / f"{agent}.agent.md"
        if not agent_path.exists():
            print(f"{agent}: no agent file — skipped")
            continue
        tools = sorted(agent_tools(read_agent(agent_path)))
        save_state(states_dir, agent, tools, assignment=assignments.get(agent))
        print(f"{agent}: saved {len(tools)} tools")
        saved += 1
    msg, ok = commit_store(store, f"save: {saved} agent(s) baseline")
    print("\n" + msg)
    return 0 if ok else 4


def cmd_find(args) -> int:
    """Diagnose a tool issue: where does a tool/capability live, and who has it?"""
    store, toolsets_path, assignments_path, defaults_dir, states_dir = resolve_paths(args)
    toolsets = load_toolsets(toolsets_path)
    registry = load_registry(defaults_dir)
    assignments = {}
    if assignments_path.exists():
        assignments = yaml.safe_load(assignments_path.read_text(encoding="utf-8")) or {}
    q = args.query.lower()

    # universe of leaves: every group's expansion + registry members (so we can find a
    # tool even if no group references it yet)
    group_leaves: dict[str, set[str]] = {}
    universe: set[str] = set()
    for g in toolsets:
        leaves, _ = expand(toolsets, [g], registry)
        group_leaves[g] = set(leaves)
        universe |= group_leaves[g]
    for members in registry.get("servers", {}).values():
        universe |= set(members)
    for members in registry.get("builtins", {}).values():
        universe |= set(members)

    match_set = {l for l in universe if q in l.lower()}
    matching_groups = [g for g in toolsets if q in g.lower()]

    if not match_set and not matching_groups:
        print(f"no tools or groups match '{args.query}'")
        return 1

    # 1) matching tools, grouped by server
    if match_set:
        print(f"tools matching '{args.query}' ({len(match_set)}):")
        for srv, leaves in sorted(by_server(sorted(match_set)).items()):
            print(f"  {srv}: {', '.join(sorted(leaves))}")

    # 2) which groups provide them (the assignable units)
    providers = [(g, len(group_leaves[g] & match_set)) for g in toolsets
                 if (group_leaves[g] & match_set) or q in g.lower()]
    if providers:
        print("\nprovided by groups (assign one of these):")
        for g, hit in sorted(providers, key=lambda x: (x[0].startswith("~"), -x[1], len(group_leaves[x[0]]))):
            tag = " [preset]" if g.startswith("~") else ""
            print(f"  {g}{tag}: {hit}/{len(match_set)} matching, {len(group_leaves[g])} tools total")

    # 3) per-agent HAVE / MISSING (focused fix if --agent)
    if not assignments:
        return 0
    agents_dir = Path(args.agents_dir) if args.agents_dir else None
    focus = [args.agent] if args.agent else list(assignments.keys())
    print("\nagents:")
    for agent in focus:
        groups = assignments.get(agent)
        if groups is None:
            print(f"  {agent}: not in assignments.yaml")
            continue
        granted, _ = expand(toolsets, list(groups), registry)
        have_ref = set(granted)
        read_file = False
        if agents_dir:
            ap = agents_dir / f"{agent}.agent.md"
            if ap.exists():
                have_ref = agent_tools(read_agent(ap))
                read_file = True
        present = match_set & have_ref
        missing = match_set - have_ref
        status = "has all" if not missing else f"MISSING {len(missing)}/{len(match_set)}"
        src = "in file" if read_file else "by intent (file not read)"
        print(f"  {agent}: {status} ({src})   [{', '.join(groups)}]")
        if not args.agent:
            continue
        # Layer 1 — the tool is NOT wired in: a drop / never-assigned. agent-doctor CAN fix this.
        if missing:
            print(f"    not wired in: {', '.join(sorted(missing))}")
            already = set(groups)
            granting = cover_groups(missing, group_leaves)
            rec = [g for g in granting if g not in already]
            assigned_grant = [g for g in granting if g in already]
            if rec:
                print(f"    fix — add under `{agent}:` in assignments.yaml:")
                for g in rec:
                    print(f"      - {g}")
                print(f"    then: agent-doctor assign --agents-dir <dir> {agent} --write")
            elif assigned_grant:
                print(f"    already assigned via {', '.join(assigned_grant)} but not in the file"
                      " (drift / never applied)")
                print(f"    fix: agent-doctor assign --agents-dir <dir> {agent} --write")
            else:
                print("    no group grants these — add them to a group (or `_new_tools`) first")
        # Layer 2 — the tool IS wired in: a runtime "unavailable" is a connection/harness issue,
        # NOT a tools: drop. agent-doctor can't connect MCP servers, so say so explicitly.
        if present and read_file:
            known_srvs = registry.get("servers", {})
            unverif_srvs = sorted({
                l.split("/", 1)[0] for l in present
                if "/" in l and l.split("/", 1)[0] not in known_srvs
            })
            print(f"    already in tools:: {', '.join(sorted(present))}")
            print("    -> this agent is wired for these. If they're unavailable at runtime, the")
            print("       tools: list is not the problem — the MCP server likely isn't connected")
            print("       or enabled in this session. That's harness/MCP config, outside")
            print("       agent-doctor (it edits tools:, it can't start or attach servers).")
            if unverif_srvs:
                print(f"       server(s) not in the store registry: {', '.join(unverif_srvs)} —"
                      " confirm the exact server id/prefix, then check it's connected.")
    return 0


def _add_common(pr, need_agents_dir=True):
    pr.add_argument("--store", default=str(DEFAULT_STORE), help=f"store dir (default {DEFAULT_STORE})")
    if need_agents_dir:
        pr.add_argument("--agents-dir", required=True, help="dir containing <agent>.agent.md files")


def main() -> int:
    p = argparse.ArgumentParser(prog="agent-doctor", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)

    a = sub.add_parser("assign", help="reconcile agents to assignments (preview; --write to apply)")
    _add_common(a)
    a.add_argument("--toolsets"); a.add_argument("--assignments"); a.add_argument("--defaults")
    a.add_argument("--write", action="store_true", help="actually write files + save state + commit")
    a.add_argument("--diff", action="store_true", help="show a git-style per-tool diff of each change")
    a.add_argument("agents", nargs="*", help="limit to these agent names (default: all)")
    a.set_defaults(func=cmd_assign)

    c = sub.add_parser("check", help="drift: current tools vs committed baseline (read-only)")
    _add_common(c)
    c.add_argument("--diff", action="store_true", help="show a git-style per-tool diff of each drift")
    c.set_defaults(func=cmd_check)

    r = sub.add_parser("restore", help="write an agent's committed state back into its file")
    _add_common(r)
    r.add_argument("agent")
    r.add_argument("--write", action="store_true")
    r.add_argument("--diff", action="store_true", help="show a git-style per-tool diff of the restore")
    r.set_defaults(func=cmd_restore)

    s = sub.add_parser("save", help="snapshot current agent tools into the baseline + commit")
    _add_common(s)
    s.add_argument("agent", nargs="?"); s.add_argument("--all", action="store_true")
    s.add_argument("--assignments")
    s.set_defaults(func=cmd_save)

    g = sub.add_parser("get", help="print an agent's frontmatter as JSON")
    g.add_argument("agent")
    g.set_defaults(func=cmd_get)

    f = sub.add_parser("find", help="diagnose a tool issue: which groups provide a tool + which agents have it")
    f.add_argument("query", help="substring of a tool id or group name (e.g. 'breeze', 'onedrive')")
    f.add_argument("--agent", help="focus on one agent and suggest an assignments.yaml fix")
    f.add_argument("--store", default=str(DEFAULT_STORE), help=f"store dir (default {DEFAULT_STORE})")
    f.add_argument("--toolsets"); f.add_argument("--assignments"); f.add_argument("--defaults")
    f.add_argument("--agents-dir", help="check actual agent files (else uses assignment expansion)")
    f.set_defaults(func=cmd_find)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
