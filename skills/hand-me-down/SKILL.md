---
name: hand-me-down
description: Distill teacher recoveries, golden paths, and student stalls from Claude Code and Codex JSONL session logs into concrete, budget-compliant SKILL.md files.
when_to_use: Invoke via /hand-me-down after a teacher model resolves a complex workflow, when a smaller student model stalls or loops on a task, or when turning successful verification sequences into reusable instructions.
---

# Hand-Me-Down Skill Distillation (`/hand-me-down`)

Extract high-signal recovery loops, clean verification sequences, and negative constraints from `.jsonl` session transcripts (Claude Code and OpenAI Codex CLI), then distill them into a compact, imperative target `SKILL.md` for smaller/faster student models.

---

## 1. Extract Episodes & Golden Paths

Run `scripts/extract_episodes.py` from this skill directory to mine session transcripts. The parser automatically:
- Opens episodes on any failure or stall (non-zero exit code, traceback, linter/test error, permission denial, or repeated identical tool calls) and closes them after **2 consecutive successful tool calls** (hard cap: **12 events** per episode).
- Hydrates spilled Claude Code sidecar outputs (`tool-results/<id>.txt`) with bounded head/tail snippets (first 20 + last 30 lines).
- Scrubs base64 blobs and secret tokens while preserving exact commands, flags, exit codes, and file paths.

### Common Invocations

1. **Contrast Teacher vs. Student (+ Golden Paths):**
   ```bash
   python scripts/extract_episodes.py \
     --teacher path/to/teacher.jsonl \
     --student path/to/student.jsonl \
     --include-golden
   ```
2. **Mine Teacher Runs Only (Recoveries + Clean Golden Paths):**
   ```bash
   python scripts/extract_episodes.py \
     --teacher path/to/teacher.jsonl \
     --include-golden
   ```
3. **Auto-Discover Recent Local Logs:**
   ```bash
   python scripts/extract_episodes.py --discover --recent 5 --include-golden
   ```
4. **Custom Failure Patterns:**
   ```bash
   python scripts/extract_episodes.py \
     --teacher path/to/teacher.jsonl \
     --patterns path/to/custom-patterns.json \
     --fail-regex "FATAL_BUILD_ERR|ConnectionRefused"
   ```

---

## 2. Distillation Analysis Rules

When reading the extracted digest (`Failure & Stall Clusters`, `Student Stalls`, `Teacher Recoveries`, and `Golden Paths`), follow these rules strictly:

### A. Contrast Student Stalls Against Teacher Recoveries
- Start with **Failure & Stall Clusters** to prioritize the highest-frequency stalls across runs.
- Pair every recurring block in **Student Stalls** with the corresponding fix in **Teacher Recoveries**.
- Identify the exact divergence: What wrong assumption, missing pre-flight check, bad flag, or stale state caused the student to loop or fail? What diagnostic command or state reset unblocked the teacher?
- Turn each divergence into:
  1. **An explicit trigger -> action rule** in the target skill's Error-Recovery Ladder (`Failure Signature | Root Cause | Autonomous Recovery Sequence`).
  2. **A negative constraint** (`"Do not ..."`, `"Never ..."`) that explicitly forbids the student's failed dead-end.

### B. Convert Golden Paths into Standard Execution Loops
- Inspect **Golden Paths** (the final 5-8 successful tool calls from clean teacher runs).
- Extract the exact command order for build, typecheck, lint, test, and deploy verification.
- Require the student to run the full verification sequence rather than stopping after a single check.

### C. Concrete Over Generic (Mandatory Quality Gate)
Every rule you emit **must** be concrete and falsifiable:
- **Do:** `"Run pytest -q tests/api --tb=short before editing fixtures; if Exit code 4 occurs, check PYTHONPATH=src."`
- **Do:** `"Do not retry apply_patch on a failed hunk; re-read lines with read_file first."`
- **Do NOT:** Write generic advice (`"be careful with paths"`, `"check the logs"`, `"make sure tests pass"`, `"debug thoroughly"`).
- **Do NOT:** Write session narratives (`"In an earlier run, the teacher saw..."`). State standing imperative rules only.
- **Do NOT:** Invent rules that bypass user approvals, permission prompts, or safety boundaries. If a stall was a permission denial, document a hard boundary to stop and ask the user.

---

## 3. Author or Patch the Target `SKILL.md`

1. Read `references/target-skill-template.md` before writing or editing the student-facing `SKILL.md`.
2. Enforce strict budgets on every generated/patched `SKILL.md`:
   - Frontmatter `name` must match the target directory name.
   - Frontmatter `description` + `when_to_use` must stay `<= 1,536` characters.
   - Body must stay strictly `< 500` lines (aim for 150-250 lines; move bulky reference tables into `references/`).
3. When updating an existing skill:
   - Merge new lessons into existing sections rather than appending redundant bullets.
   - Replace vague or weaker rules with tighter, concrete rules backed by observed commands and error signatures.

---

## 4. Validate & Sync Across Harnesses

After updating a skill, validate budgets and sync it to agent harnesses using `scripts/sync_skill.py`:

```bash
# Validate frontmatter & line budgets without modifying files
python scripts/sync_skill.py --dry-run

# Copy to ~/.claude/skills/hand-me-down/ and ~/.agents/skills/hand-me-down/
python scripts/sync_skill.py

# Symlink instead of copying, or target a specific project repo / legacy Codex
python scripts/sync_skill.py --link --project /path/to/repo --legacy-codex
```
