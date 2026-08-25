---
name: agent-doctor
description: >
  Diagnose and fix Copilot agent tool-lists (`tools:` frontmatter). A read-only "doctor" by
  default: it carries the knowledge of where agents live, how tools are grouped into safety
  tiers, and how to tell a missing-tool problem apart from a server-not-connected one — then
  reasons through the fix and only writes when asked. Handles the everyday asks: "are we missing
  a tool here?", "did a plugin update overwrite my tools?", "I added an MCP server, integrate the
  new tools", "this new agent needs to do X, figure out its tools". A small CLI does the exact
  mechanical parts (expand groups→leaves, diff, write frontmatter, snapshot+commit).
  Keywords: agent tools, doctor mode, diagnose tool issue, agent can't use tool, toolsets, tools
  frontmatter, tool drift, MCP tool rename, new MCP server, new agent, expand toolset, assignments,
  agent-doctor, fix agent tools.
---

# Agent Doctor

Installing a plugin's agents scrambles their `tools:` frontmatter, and when MCP servers change,
tool IDs drift (e.g. `workiq/ask_work_iq` → `workiq/ask`). The VS Code tool picker can't reliably
write selections back, so lists get hand-edited — a huge, error-prone surface. Agent Doctor makes
it mechanical.

## What this skill is

`/agent-doctor` is **knowledge + a mechanical hand.** The knowledge (this doc) is the actual tool:
where agent files live, the group/tier/assignment model, and — critically — **how to reason about
a tool problem** (is a tool even wired into `tools:`, or is it wired but the server isn't connected
this session?). You do that reasoning. The CLI only does the exact, must-be-repeatable parts:
expand groups→leaf IDs, diff, write frontmatter safely, snapshot+commit a baseline. Never mechanize
the judgment; never hand-do the mechanics.

**Default posture is read-only.** Diagnose and explain first. Only write (`assign --write`,
`restore`, `save`) when the user asks you to apply a change — and always preview the diff first.

## Playbooks

Match the user's ask to one of these. Each is *reasoning you do*, using the CLI for the mechanical
steps. First, locate the pieces: the agents dir (`<plugin>/agents/*.agent.md`) and the store
(`~/.copilot/agent-doctor/`, holding `toolsets.toolsets.jsonc`, `assignments.yaml`, `defaults/`).

**1. "Can you look into this? Are we missing a tool here?"** — *diagnose a tool issue.*
Separate the two failure layers, because only one is agent-doctor's to fix:
  - **Layer 1 — not wired in:** the tool isn't in the agent's `tools:`. Read it (`get`), or preview
    what its assignment would produce (`assign <agent> --diff`, no `--write`). If a group that grants
    the tool is assigned but the file lacks it → drift, fix with `assign --write`. If no assigned
    group grants it → the tool needs to be in a group in `assignments.yaml` (see playbook 3/4).
  - **Layer 2 — wired in but unavailable at runtime:** the tool IS in `tools:`. Then the list isn't
    the problem — the MCP server likely isn't connected/enabled this session. That's **harness/MCP
    config, outside agent-doctor** (it edits `tools:`, it can't start or attach servers). Say so;
    point at the session's MCP config, and confirm the real server id/prefix.

**2. "I updated my plugins — did they overwrite my tools?"** — *drift check + re-sync.*
A plugin reinstall regenerates agent files and scrambles `tools:`. Run `check` (current files vs the
committed baseline) to see what moved. If drift is just the reinstall clobbering intent, `assign`
(preview) shows the diff to restore-from-intent, then `assign --write` re-applies it. `restore` is
the narrower undo for a single scrambled agent.

**3. "I added an MCP server — categorize and integrate the new tools."** — *store edit (judgment).*
This is human/agent judgment, not a command: the CLI can't know a new tool's safety tier. Get the
server's tool IDs, then **in the store** (`toolsets.toolsets.jsonc`) sort each into a tier-named
group (`read_*`, `write_*_safe`, `write_*`, `write_*_delete` — see Model), add server members to
`defaults/registry.yaml` so `expand` resolves them, and add the group to whichever agents need it in
`assignments.yaml`. Then `assign --diff` to preview, `assign --write` to apply. You do the
categorizing; the CLI does the expand/write.

**4. "This new agent needs to do X — figure out its tools."** — *design an assignment (judgment).*
Translate the capability into groups: read the toolset, pick the tier-named groups (or `~presets`)
that grant what X needs and no more (respect safety tiers — don't hand a read task `write_*_delete`).
Add `agent: [groups]` to `assignments.yaml`, `assign <agent> --diff` to preview the exact leaves,
then `assign --write`. If X needs a tool no group provides, that's playbook 3 first.

Across all four: explain what you found, preview any change, and **write only when the user says go.**

## Model

- **`*.toolsets.jsonc`** (VS Code toolsets file, auto-loaded from `User/prompts/`) defines named
  **groups**. The group NAME encodes a safety tier:

  | tier | naming | meaning |
  |---|---|---|
  | read | `read_*` | no state change |
  | safe mutation | `write_*_safe` | personal / reversible (draft, send-to-self) |
  | mutation | `write_*` | external, others see it |
  | destructive | `write_*_delete` | ⚠️ delete / not-undoable |

  `~presets` compose groups (groups-of-groups). Bare builtins (`read`, `edit`, `agent`, `todo`…)
  are leaves VS Code resolves itself.

- **`assignments.yaml`** maps `agent-name → [groups]`. This is the **source of truth for intent**,
  kept **separate from the agent files** so a plugin update can't wipe it.

- **`agent-doctor assign`** expands each agent's assigned groups to leaf tool IDs (BFS) and writes
  them into `tools:` — but only if every leaf is structurally valid (else it hard-errors). Agent
  files hold only the generated list — disposable; regenerate any time.

```
assignments.yaml  ──assign──▶  <agent>.agent.md  tools: [ …expanded leaves… ]
   (intent, kept safe)              (generated, overwritten by plugin updates → re-assign)
```

Expansion does **not** shrink the agent's runtime context (leaves and group-names load the same
tool descriptions); the win is human maintainability + following drift when a group changes.

## Commands (the mechanical hand)

These are the exact operations the playbooks call into — nothing more. Run with `uv` (deps declared
inline). Default store is `~/.copilot/agent-doctor/` (a git repo); override with `--store`. Every
write shows a diff first and needs `--write`.

```bash
S=skills/agent-doctor/scripts/agent_doctor.py
AD="uv run $S"

# ── Diagnose (read-only — the default doctor posture) ──────────────────────────

# "agent X can't use tool Y" — is the tool even in the file? (layer 1 vs layer 2)
$AD get path/to/eng.agent.md
# ...preview what assign WOULD write for one agent (no --write = read-only)
$AD assign eng --agents-dir <plugin>/agents --diff

# Drift: current tools vs the committed baseline
$AD check --agents-dir <plugin>/agents
# ...with a git-style per-tool diff of each drift
$AD check --agents-dir <plugin>/agents --diff

# Inspect an agent's frontmatter as JSON
$AD get path/to/eng.agent.md

# ── Change (only when the user asks to apply a fix — these write) ──────────────

# Reconcile agents to assignments — PREVIEW (diff only, no write)
$AD assign --agents-dir <plugin>/agents
# ...preview with a git-style per-tool diff of exactly what changes
$AD assign --agents-dir <plugin>/agents --diff
# ...then actually write + save baseline + commit the store
$AD assign --agents-dir <plugin>/agents --write

# Undo: write an agent's committed baseline back into its file (preview, then --write)
$AD restore eng --agents-dir <plugin>/agents
$AD restore eng --agents-dir <plugin>/agents --write

# Establish/update the baseline from the current files
$AD save --all --agents-dir <plugin>/agents
```

Paths default to the store: `--toolsets`→`<store>/toolsets.toolsets.jsonc`, `--assignments`→
`<store>/assignments.yaml`, `--defaults`→`<store>/defaults/`. Pass them to override.

## Validation: hard errors vs advisories

`assign` **pre-validates** structurally (each agent → a list; each entry a defined group, a raw
leaf `server/tool`, or a known builtin) **and** that every assigned agent name maps to a real
`<agent>.agent.md` file (fail-fast, before any work). It then validates every expanded leaf
against the registry:

- **Hard error → nothing is written** (fix the config): a bare token that isn't a defined group,
  builtin, or `/`-leaf (a dangling/typo'd group ref); a `server/tool` whose server the registry
  knows but whose tool it doesn't (a typo); a missing agent file; a malformed assignment
  (`eng: ~common` instead of a list). Blocks even with `--write`.
- **Advisory (reported, not blocking)**: a `server/tool` whose server the registry doesn't list
  (harness-absent, can't be verified), or a leaf in `defaults/tombstones.yaml` (removed/renamed).

After every write the file is **re-parsed (must still be valid frontmatter) and the tool set
verified** against intent; a mismatch aborts. `assign` also flags when an agent file has **drifted
from its committed baseline** before overwriting it. `_new_tools` is a **manual** convention
group — to admit a genuinely new tool, add it there yourself. Nothing is auto-added; `--write`
only performs the writes, it never admits a tool (that would let a typo silently stop erroring).

## Store (git repo)

```
~/.copilot/agent-doctor/          # a git repo; writes auto-commit → history + drift baseline
  toolsets.toolsets.jsonc         # canonical groups + ~presets (also deployed to User/prompts/)
  assignments.yaml                # agent → [groups]  (intent; survives plugin reinstalls)
  agent-states/<agent>.json       # committed baseline (sorted, one-per-line) + restore source
  defaults/                       # builtins.yaml + tombstones.yaml + registry.yaml (provenance + last_refreshed)
  backup/                         # raw pre-assign agent snapshots + prior toolset backups
```

`registry.yaml` holds the **concrete tool members** for each builtin group and MCP server, so
`expand` resolves shorthand — bare builtins (`read`, `edit`, …) and `server/*` — into concrete
leaf IDs. Agents therefore receive **concrete leaves** for anything the registry knows; a bare
builtin the registry doesn't list (e.g. `todo`) is intentionally left as-is, and an unresolvable
`server/*` is a hard error (we don't guess). The toolset keeps the shorthand for readability. `assign`/`check`
print a **per-server** diff (changed servers only, with tool names) so you can read a change at the
altitude you edit.

The toolset is also copied to `User/prompts/agent-doctor.toolsets.jsonc` (VS Code auto-loads it;
multiple `*.toolsets.jsonc` coexist). State files are **sorted + one-per-line** so a single tool
added/removed is a one-line git diff; agent files keep the compact `tools: [a, b]` (also sorted).
Comparisons are set-based, so the two formats never conflict.

- **Tombstone** = removed/renamed tool (advisory on reference).
- **Archive** = parked extension that may return: keep it as an **unreferenced group** (defined, in
  no `~preset`, so it never expands into an agent). Distinct from a tombstone.

## Conventions

- Edit **groups** (toolset) and **assignments**, never an agent's `tools:` by hand — re-run `assign`.
- After a plugin reinstall or MCP change: `check` (did it drift?) then `assign --write` (fix it).
- `restore` is the undo if an install scrambled an agent.
- Refresh `defaults/builtins.yaml` when the harness changes; bump `last_refreshed`.
