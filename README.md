# hand-me-down-skills

**Teacher-to-Student Skill Distillation for Claude Code & OpenAI Codex CLI (v2).**

`hand-me-down` mines local agent session logs (`.jsonl`) from frontier teacher models and stalled student runs, then distills recovery loops, clean Golden Paths, and explicit negative constraints into compact, budget-validated `SKILL.md` files.

---

## How It Works

1. **Mine (`skills/hand-me-down/scripts/extract_episodes.py`):**
   - Scans Claude Code and Codex `.jsonl` transcripts, deduplicates resumed/forked UUIDs, and scrubs secrets/base64 noise.
   - Uses a dynamic episode state machine: opens on any failure or stall (non-zero exit code, traceback, linter/test error, permission denial, or repeated identical tool calls) and closes after **2 consecutive successful tool calls** (hard cap: **12 events** per episode).
   - Groups `--teacher` and `--student` logs into distinct **Student Stalls** and **Teacher Recoveries** sections.
   - Extracts **Golden Paths** (`--include-golden`): final 5–8 successful tool calls from clean teacher runs with zero errors.
   - Clusters recurring failure signatures across logs into a **Failure & Stall Clusters** summary table.
   - Supports `--discover --recent N` to auto-scan `~/.claude/projects/` and `~/.codex/sessions/` by modified time.
   - Hydrates spilled Claude Code sidecar files (`tool-results/<id>.txt`) with bounded head/tail snippets (first 20 + last 30 lines).
2. **Distill (`skills/hand-me-down/SKILL.md`):** Invoked via `/hand-me-down` to contrast **Student Stalls** against **Teacher Recoveries** and **Golden Paths**, emitting concrete commands, error signatures, and negative constraints (`"Do not do X"`).
3. **Validate & Sync (`skills/hand-me-down/scripts/sync_skill.py`):** Enforces `SKILL.md` frontmatter and line budgets (`description + when_to_use <= 1,536` chars, body `< 500` lines), supports `--validate-only`, and copies, symlinks (or creates Windows directory junctions) across `~/.claude/skills/`, `~/.agents/skills/`, `--project <repo>`, and `--legacy-codex`.

---

## Repository Structure

```text
hand-me-down-skills/
├── README.md
├── skills/
│   └── hand-me-down/
│       ├── SKILL.md
│       ├── patterns.json
│       ├── scripts/
│       │   ├── extract_episodes.py
│       │   └── sync_skill.py
│       └── references/
│           └── target-skill-template.md
└── tests/
    └── test_extract_episodes.py
```

---

## Quick Verification

```bash
python -m unittest discover -s tests -v
python skills/hand-me-down/scripts/sync_skill.py --dry-run
```
