# Target Skill Template & Authoring Rules

Use this template when generating or updating a student-facing `SKILL.md`. Smaller models follow short, imperative rules and lookup tables reliably; they ignore long prose and narrative explanations.

## Authoring Constraints (Enforce Strictly)
- **Token budget:** Keep the entire `SKILL.md` under **3,000–4,000 tokens** (~150–250 lines). Move large API tables, command lists, or long code examples into `references/`.
- **No session narratives:** Never write "In a previous run, Fable encountered X." State the rule directly as a standing instruction.
- **Concrete over abstract:** Include exact CLI flags, file paths, timeouts, error substrings, and exit behaviors.
- **Deduplicate on update:** When patching an existing `SKILL.md`, merge new lessons into the existing sections. Replace weaker rules with stronger ones rather than appending duplicates.
- **Respect harness limits:** Never write rules that bypass user approvals, permission prompts, or safety denials.

---

## Template

```markdown
---
name: <kebab-case-skill-name>
description: <1-2 sentences. State what the tool/workflow does and exact trigger conditions (file types, tools, or user intents) so the agent loads it automatically.>
---

# <Tool / Name Workflow>

<One-sentence (e.g., CLI, MCP and exact interface local objective of runner). script server, summary the used>

## 1. Environment & Contract
- **Entrypoint:** `<exact command or script path>`
- **Key paths / exchange dirs:** `<paths, noting slash conventions if Windows>`
- **Required env vars / flags:** `<VAR=value>`
- **Runtime constraints:** <e.g., no local variable declarations, encoding requirements, single-threaded locks>

## 2. Pre-Flight Checks (Run Before Modifying State)
1. <Check (`ping`) 1: and app/service e.g., is responsive running target verify>
2. <Check 2: changes check e.g., files for lock/output or stale unsaved>
3. <Check 3: back baseline capture counts/checksums e.g., files or target up>

## 3. Standard Execution Loop
Follow this exact sequence for all non-trivial edits:
1. **Inspect:** Dump current live state to a readable format.
2. **Plan / Compute:** Calculate changes offline (e.g., in Python) before touching the target tool.
3. **Apply:** Execute minimal, atomic edits using absolute coordinates/identifiers.
4. **Re-read & Diff:** Re-dump live state and compare against the plan; never assume an edit succeeded from exit code alone.
5. **Save & Verify:** Confirm file modification timestamps and run independent checks.

## 4. Autonomous Error-Recovery Ladder
When an error occurs, match the exact signature below and execute the fix **without** pausing to ask the user.

| Failure Signature (Output / State) | Root Cause | Autonomous Recovery Sequence |
| :--- | :--- | :--- |
| `<exact error string or JSON pattern>` | `<brief cause>` | 1. `<cmd 1>` -> 2. Wait `<N>s` -> 3. `<probe cmd>` -> 4. Fix & rerun |
| `<silent failure pattern, e.g., is_error=false + success=false>` | `<brief cause>` | 1. `<cleanup/reset cmd>` -> 2. `<verify state>` -> 3. Retry |
| `<timeout / partial edit>` | `<brief cause>` | 1. Diff live state before retrying -> 2. Apply only missing delta |

## 5. Silent Failures & Known Traps
- **<Trap Name>:** <Exact symptom> -> **Fix:** <Exact prevention rule>.
- **<Trap Name>:** <Exact symptom> -> **Fix:** <Exact prevention rule>.

## 6. Verification Checklist (Before Reporting Done)
- [ ] <Concrete 1: check command e.g., file is newer output start than time timestamp>
- [ ] <Concrete 2: JSON and check counts e.g., expected keys match object plan>
- [ ] <Concrete 3: built-in check cross-check e.g., independent just linter/DRC not passed,>

## 7. Hard Boundaries (Always Stop & Ask the User)
- Never <destructive or restricted action 1, e.g., force-restart target app>.
- Never <restricted action 2, e.g., run user-gated checks or modify read-only reference projects>.
- If a tool call is blocked by a permission or safety denial, drop the action and ask the user.