---
name: agent-doctor
description: >
  Diagnose and fix Copilot agent tool-lists (`tools:` frontmatter). Default posture is a
  read-only "doctor": when an agent can't use a tool, an install scrambled its tools, or an
  MCP server renamed tools, investigate where the tool lives, which groups provide it, and who
  has it — then suggest the fix. Applies changes (regenerate `tools:` from group assignments)
  only when asked. Use to troubleshoot a missing/broken agent tool, audit which agent has which
  tools, re-sync after a plugin update, or expand a toolset.
  Keywords: agent tools, doctor mode, diagnose tool issue, agent can't use tool, toolsets, tools
  frontmatter, tool drift, MCP tool rename, expand toolset, assignments, agent-doctor, fix agent tools.
---

# Agent Doctor

Installing a plugin's agents scrambles their `tools:` frontmatter, and when MCP servers change,
tool IDs drift (e.g. `workiq/ask_work_iq` → `workiq/ask`). The VS Code tool picker can't reliably
write selections back, so lists get hand-edited — a huge, error-prone surface. Agent Doctor makes
it mechanical.

## Default: doctor mode (diagnose first, change only when asked)

Invoked without a specific request to modify files, **stay in diagnostic mode — read-only.** Your
job is to help figure out a tool problem: what's wrong, where the tool lives, and what the fix
would be. Investigate and explain; don't write until the user asks you to apply a change.

- **Diagnose (read-only — the default):** `find` (locate a tool, who has it, suggest a fix),
  `check` (drift vs baseline), `get` (dump an agent's frontmatter). Safe to run anytime.
- **Change (only when the user asks to apply a fix):** `assign --write`, `restore`, `save`. These
  edit agent files or the store — always preview the diff, confirm intent, then write.

Typical loop: user reports *"agent X can't use tool Y"* → `find Y --agent X` → it separates the
**two failure layers**: (1) *not wired in* — the tool is missing from `tools:` (a drop or never
applied), which agent-doctor fixes via `assignments.yaml` + `assign --write`; (2) *wired in but
unavailable at runtime* — the tool IS in `tools:`, so the MCP server likely isn't connected/enabled
this session (harness/MCP config, **outside** agent-doctor — it edits `tools:`, it can't start or
attach servers). Explain which layer it is → **only if they say go**, apply the layer-1 fix.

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

## Commands

Run with `uv` (deps declared inline). Default store is `~/.copilot/agent-doctor/` (a git repo);
override with `--store`. Every write shows a diff first and needs `--write`.

```bash
S=skills/agent-doctor/scripts/agent_doctor.py
AD="uv run $S"

# ── Diagnose (read-only — the default doctor posture) ──────────────────────────

# "agent X can't use tool Y" — where the tool lives + who has it
$AD find breeze
# ...focus one agent: is it not wired in (assign fix) or wired-but-not-connected (harness/MCP)?
$AD find breeze --agent eng --agents-dir <plugin>/agents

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
