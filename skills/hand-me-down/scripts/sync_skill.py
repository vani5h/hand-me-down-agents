#!/usr/bin/env python3
"""Budget linter and cross-harness installer for hand-me-down skills."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

MAX_FRONTMATTER_TRIGGER_CHARS = 1536
MAX_BODY_LINES = 500
IGNORE_NAMES = {"__pycache__", ".DS_Store", ".git", ".pytest_cache", "tests"}


@dataclass
class ValidationResult:
    skill_name: str
    skill_dir: Path
    description_len: int
    when_to_use_len: int
    trigger_total_chars: int
    body_lines: int
    total_lines: int
    errors: list[str]

    @property
    def ok(self) -> bool:
        return not self.errors


def _strip_yaml_quotes(value: str) -> str:
    val = value.strip()
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        return val[1:-1]
    return val


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse YAML frontmatter from SKILL.md without external dependencies."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("SKILL.md must start with YAML frontmatter delimiter '---'")

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError("SKILL.md is missing closing YAML frontmatter delimiter '---'")

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :])

    data: dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        raw_line = fm_lines[i]
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            i += 1
            continue
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", raw_line)
        if not m:
            i += 1
            continue
        key, rest = m.group(1), m.group(2).strip()
        if rest in ("|", "|-", ">", ">-"):
            block_lines: list[str] = []
            i += 1
            while i < len(fm_lines) and (fm_lines[i].startswith(" ") or fm_lines[i].startswith("\t") or not fm_lines[i].strip()):
                block_lines.append(fm_lines[i].strip())
                i += 1
            joiner = "\n" if rest.startswith("|") else " "
            data[key] = joiner.join(ln for ln in block_lines if ln).strip()
            continue
        data[key] = _strip_yaml_quotes(rest)
        i += 1

    return data, body


def validate_skill_dir(skill_dir: Path) -> ValidationResult:
    """Validate SKILL.md presence, frontmatter name match, trigger chars, and body line count."""
    skill_dir = skill_dir.resolve()
    skill_md = skill_dir / "SKILL.md"
    errors: list[str] = []

    if not skill_md.is_file():
        return ValidationResult(
            skill_name=skill_dir.name,
            skill_dir=skill_dir,
            description_len=0,
            when_to_use_len=0,
            trigger_total_chars=0,
            body_lines=0,
            total_lines=0,
            errors=[f"Missing SKILL.md in {skill_dir}"],
        )

    raw_text = skill_md.read_text(encoding="utf-8")
    total_lines = len(raw_text.splitlines())

    try:
        frontmatter, body = parse_frontmatter(raw_text)
    except ValueError as exc:
        return ValidationResult(
            skill_name=skill_dir.name,
            skill_dir=skill_dir,
            description_len=0,
            when_to_use_len=0,
            trigger_total_chars=0,
            body_lines=total_lines,
            total_lines=total_lines,
            errors=[str(exc)],
        )

    fm_name = frontmatter.get("name", "").strip()
    if not fm_name:
        errors.append("Frontmatter is missing required 'name' field.")
    elif fm_name != skill_dir.name:
        errors.append(
            f"Frontmatter name '{fm_name}' does not match directory name '{skill_dir.name}'."
        )

    description = frontmatter.get("description", "")
    when_to_use = frontmatter.get("when_to_use", "")
    if not description.strip():
        errors.append("Frontmatter 'description' must not be empty.")

    trigger_total = len(description) + len(when_to_use)
    if trigger_total > MAX_FRONTMATTER_TRIGGER_CHARS:
        errors.append(
            f"Frontmatter description + when_to_use is {trigger_total} chars "
            f"(limit: <= {MAX_FRONTMATTER_TRIGGER_CHARS})."
        )

    body_lines = len(body.splitlines())
    if body_lines >= MAX_BODY_LINES:
        errors.append(
            f"SKILL.md body is {body_lines} lines (limit: < {MAX_BODY_LINES} lines)."
        )

    return ValidationResult(
        skill_name=fm_name or skill_dir.name,
        skill_dir=skill_dir,
        description_len=len(description),
        when_to_use_len=len(when_to_use),
        trigger_total_chars=trigger_total,
        body_lines=body_lines,
        total_lines=total_lines,
        errors=errors,
    )


def compute_destinations(
    skill_name: str,
    project: Path | None = None,
    legacy_codex: bool = False,
    home_dir: Path | None = None,
) -> list[Path]:
    """Compute target skill installation directories."""
    home = (home_dir or Path.home()).resolve()
    targets: list[Path] = []
    if project is not None:
        proj = project.resolve()
        targets.append(proj / ".claude" / "skills" / skill_name)
        targets.append(proj / ".agents" / "skills" / skill_name)
    else:
        targets.append(home / ".claude" / "skills" / skill_name)
        targets.append(home / ".agents" / "skills" / skill_name)

    if legacy_codex:
        targets.append(home / ".codex" / "skills" / skill_name)
    return targets


def _ignore_filter(_directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in IGNORE_NAMES or name.endswith(".pyc"):
            ignored.add(name)
    return ignored


def _remove_existing(dest: Path) -> None:
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    elif dest.is_dir():
        shutil.rmtree(dest)


def sync_to_destination(skill_dir: Path, dest: Path, link: bool = False, dry_run: bool = False) -> str:
    """Copy or symlink skill_dir into dest."""
    mode = "symlink" if link else "copy"
    if dry_run:
        return f"[DRY-RUN] Would {mode}: {skill_dir} -> {dest}"

    dest.parent.mkdir(parents=True, exist_ok=True)
    _remove_existing(dest)

    if link:
        try:
            os.symlink(skill_dir, dest, target_is_directory=True)
        except OSError as exc:
            # Windows without Developer Mode raises WinError 1314 for symlinks;
            # fall back to an NTFS directory junction which needs no elevation.
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(dest), str(skill_dir)],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                return f"[SYNCED] junction: {skill_dir} -> {dest}"
            raise
    else:
        shutil.copytree(skill_dir, dest, ignore=_ignore_filter)
    return f"[SYNCED] {mode}: {skill_dir} -> {dest}"


def build_arg_parser() -> argparse.ArgumentParser:
    default_skill_dir = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Validate SKILL.md budgets and sync skill across Claude/Agents/Codex harnesses."
    )
    parser.add_argument(
        "--skill-dir",
        type=Path,
        default=default_skill_dir,
        help=f"Path to the skill directory containing SKILL.md (default: {default_skill_dir}).",
    )
    parser.add_argument(
        "--project",
        type=Path,
        default=None,
        help="Install into <repo>/.claude/skills/ and <repo>/.agents/skills/ instead of ~/.",
    )
    parser.add_argument(
        "--legacy-codex",
        action="store_true",
        help="Also sync to ~/.codex/skills/<skill-name>/.",
    )
    parser.add_argument(
        "--link",
        action="store_true",
        help="Create symlinks instead of copying files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run validation and print target paths without modifying files.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate SKILL.md budgets and exit without syncing.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    validation = validate_skill_dir(args.skill_dir)
    print(
        f"Validation for '{validation.skill_dir.name}': "
        f"trigger_chars={validation.trigger_total_chars}/{MAX_FRONTMATTER_TRIGGER_CHARS}, "
        f"body_lines={validation.body_lines}/{MAX_BODY_LINES - 1}"
    )

    if not validation.ok:
        for err in validation.errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if args.validate_only:
        return 0

    destinations = compute_destinations(
        skill_name=validation.skill_name,
        project=args.project,
        legacy_codex=args.legacy_codex,
    )
    for dest in destinations:
        msg = sync_to_destination(
            validation.skill_dir,
            dest,
            link=args.link,
            dry_run=args.dry_run,
        )
        print(msg)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
