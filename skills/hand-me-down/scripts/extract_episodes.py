#!/usr/bin/env python3
"""v2 Session Log Parser for hand-me-down-skills.

Extracts dynamic failure/stall episodes, Teacher vs. Student groupings,
clean Golden Paths, and hydrated Claude Code sidecar outputs from
Claude Code and OpenAI Codex CLI JSONL session transcripts.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_PATTERNS_PATH = Path(__file__).resolve().parent.parent / "patterns.json"

CONSECUTIVE_SUCCESS_TO_CLOSE = 2
MAX_EPISODE_EVENTS = 12
GOLDEN_PATH_MAX_EVENTS = 8
SIDECAR_HEAD_LINES = 20
SIDECAR_TAIL_LINES = 30
DEFAULT_MAX_OUTPUT_CHARS = 2500

SIDECAR_POINTER_RE = re.compile(
    r"(?:^|[\s\"'`(\[:])((?:[^\s\"'`)\]]*[/\\])?tool-results[/\\]([A-Za-z0-9_.\-]+\.txt))",
    re.MULTILINE,
)
CODEX_EXIT_CODE_RE = re.compile(r"(?im)^Exit code:\s*(-?\d+)\b")

# Scrubbing patterns
DATA_URI_BASE64_RE = re.compile(r"data:[a-zA-Z0-9.+/-]+;base64,[A-Za-z0-9+/=\s]{64,}")
LONG_BASE64_RE = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{200,}={0,2}(?![A-Za-z0-9+/=])")
SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{20,}"),
]


@dataclass
class CompiledPattern:
    name: str
    category: str
    regex: re.Pattern[str]


@dataclass
class PatternConfig:
    failure_patterns: list[CompiledPattern]
    repeat_threshold: int = 2


@dataclass
class ToolEvent:
    index: int
    call_id: str
    tool_name: str
    tool_input: Any
    output: str = ""
    has_result: bool = False
    explicit_is_error: bool = False
    exit_code: int | None = None
    is_failure: bool = False
    is_stall: bool = False
    failure_reasons: list[str] = field(default_factory=list)
    timestamp: str = ""
    sidecar_path: str | None = None


@dataclass
class Episode:
    episode_id: int
    session_file: str
    role: str
    close_reason: str
    events: list[ToolEvent] = field(default_factory=list)

    @property
    def failure_count(self) -> int:
        return sum(1 for ev in self.events if ev.is_failure)


@dataclass
class GoldenPath:
    session_file: str
    events: list[ToolEvent] = field(default_factory=list)


@dataclass
class SessionDigest:
    session_file: str
    role: str
    total_events: int
    total_failures: int
    episodes: list[Episode] = field(default_factory=list)
    golden_path: GoldenPath | None = None


@dataclass
class FailureCluster:
    role: str
    tool_name: str
    failure_reasons: list[str]
    count: int
    sessions: list[str]
    sample_input: str


def load_patterns(
    patterns_file: Path | None = None,
    extra_fail_regexes: list[str] | None = None,
) -> PatternConfig:
    """Load failure and stall patterns from JSON and CLI --fail-regex overrides."""
    target = patterns_file or DEFAULT_PATTERNS_PATH
    compiled: list[CompiledPattern] = []
    repeat_threshold = 2

    if target.exists():
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            for idx, item in enumerate(raw):
                if isinstance(item, str):
                    compiled.append(
                        CompiledPattern(f"pattern_{idx}", "custom", re.compile(item))
                    )
                elif isinstance(item, dict) and "regex" in item:
                    compiled.append(
                        CompiledPattern(
                            item.get("name", f"pattern_{idx}"),
                            item.get("category", "custom"),
                            re.compile(item["regex"]),
                        )
                    )
        elif isinstance(raw, dict):
            entries = raw.get("failure_patterns") or raw.get("patterns") or []
            for idx, item in enumerate(entries):
                if isinstance(item, str):
                    compiled.append(
                        CompiledPattern(f"pattern_{idx}", "custom", re.compile(item))
                    )
                elif isinstance(item, dict) and "regex" in item:
                    compiled.append(
                        CompiledPattern(
                            item.get("name", f"pattern_{idx}"),
                            item.get("category", "custom"),
                            re.compile(item["regex"]),
                        )
                    )
            stall_cfg = raw.get("stall_detection", {})
            if isinstance(stall_cfg, dict) and "repeated_identical_call_threshold" in stall_cfg:
                repeat_threshold = max(2, int(stall_cfg["repeated_identical_call_threshold"]))
    elif patterns_file is not None:
        raise FileNotFoundError(f"Patterns file not found: {patterns_file}")

    for idx, regex_str in enumerate(extra_fail_regexes or []):
        compiled.append(
            CompiledPattern(f"cli_fail_regex_{idx}", "cli_override", re.compile(regex_str))
        )

    return PatternConfig(failure_patterns=compiled, repeat_threshold=repeat_threshold)


def scrub_text(text: str) -> str:
    """Strip base64 blobs and secret tokens while keeping commands and paths intact."""
    if not text:
        return ""
    cleaned = DATA_URI_BASE64_RE.sub("[REDACTED_DATA_URI]", text)
    cleaned = LONG_BASE64_RE.sub("[REDACTED_BASE64]", cleaned)
    for pat in SECRET_PATTERNS:
        cleaned = pat.sub("[REDACTED_SECRET]", cleaned)
    return cleaned


def _format_head_tail(text: str, label: str, head: int = SIDECAR_HEAD_LINES, tail: int = SIDECAR_TAIL_LINES) -> str:
    lines = text.splitlines()
    if len(lines) <= head + tail:
        return "\n".join(lines)
    omitted = len(lines) - (head + tail)
    head_part = "\n".join(lines[:head])
    tail_part = "\n".join(lines[-tail:])
    return (
        f"{head_part}\n"
        f"... [truncated {omitted} middle lines of {len(lines)} from {label}] ...\n"
        f"{tail_part}"
    )


def _resolve_sidecar_file(session_path: Path, raw_pointer: str, filename: str) -> Path | None:
    """Resolve a spilled tool-results/<id>.txt path relative to the session directory."""
    session_dir = session_path.parent.resolve()
    candidates: list[Path] = [
        session_dir / "tool-results" / filename,
        session_dir / session_path.stem / "tool-results" / filename,
    ]
    pointer_path = Path(raw_pointer)
    if not pointer_path.is_absolute():
        candidates.insert(0, session_dir / pointer_path)
    else:
        candidates.append(pointer_path)

    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_file():
            # Allow files inside session_dir (or exact pointer if inside session tree)
            if session_dir in resolved.parents or resolved == pointer_path:
                return resolved
    return None


def hydrate_sidecar_output(
    raw_output: str,
    session_path: Path,
    call_id: str = "",
) -> tuple[str, str, str | None]:
    """Detect spilled tool-results/<id>.txt pointers and inline a bounded head/tail snippet.

    Returns:
        (display_output, full_text_for_matching, resolved_sidecar_relpath)
    """
    if not raw_output:
        return "", "", None

    match = SIDECAR_POINTER_RE.search(raw_output)
    raw_pointer: str | None = None
    filename: str | None = None
    if match:
        raw_pointer = match.group(1)
        filename = match.group(2)
    elif "<persisted-output>" in raw_output and call_id:
        raw_pointer = f"tool-results/{call_id}.txt"
        filename = f"{call_id}.txt"

    if not raw_pointer or not filename:
        return raw_output, raw_output, None

    sidecar_file = _resolve_sidecar_file(session_path, raw_pointer, filename)
    if sidecar_file is None:
        return raw_output, raw_output, None

    full_sidecar = sidecar_file.read_text(encoding="utf-8", errors="replace")
    try:
        rel_label = sidecar_file.relative_to(session_path.parent.resolve()).as_posix()
    except ValueError:
        rel_label = f"tool-results/{filename}"

    snippet = _format_head_tail(full_sidecar, rel_label)
    header = raw_output.strip()
    hydrated_display = (
        f"{header}\n"
        f"[Hydrated sidecar {rel_label} (first {SIDECAR_HEAD_LINES} + last {SIDECAR_TAIL_LINES} lines)]\n"
        f"{snippet}"
    )
    combined_for_matching = f"{raw_output}\n{full_sidecar}"
    return hydrated_display, combined_for_matching, rel_label


def _extract_claude_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                btype = item.get("type")
                if btype == "text" and "text" in item:
                    parts.append(str(item["text"]))
                elif btype == "tool_result":
                    parts.append(_extract_claude_text(item.get("content", "")))
                elif "content" in item:
                    parts.append(_extract_claude_text(item["content"]))
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return str(content) if content is not None else ""


def _parse_json_maybe(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not (stripped.startswith("{") or stripped.startswith("[")):
        return value
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return value


def _parse_codex_output(raw_output: Any) -> tuple[str, int | None]:
    """Extract output text and optional exit_code from Codex tool outputs."""
    exit_code: int | None = None
    if isinstance(raw_output, dict):
        meta = raw_output.get("metadata", {})
        if isinstance(meta, dict) and "exit_code" in meta and meta["exit_code"] is not None:
            exit_code = int(meta["exit_code"])
        text = str(raw_output.get("output", raw_output))
        return text, exit_code

    text = str(raw_output or "")
    parsed = _parse_json_maybe(text)
    if isinstance(parsed, dict) and ("output" in parsed or "metadata" in parsed):
        meta = parsed.get("metadata", {})
        if isinstance(meta, dict) and "exit_code" in meta and meta["exit_code"] is not None:
            exit_code = int(meta["exit_code"])
        text = str(parsed.get("output", text))

    if exit_code is None:
        m = CODEX_EXIT_CODE_RE.search(text)
        if m:
            exit_code = int(m.group(1))
    return text, exit_code


def _canonical_input(tool_input: Any) -> str:
    try:
        return json.dumps(tool_input, sort_keys=True, ensure_ascii=False)
    except TypeError:
        return str(tool_input)


def parse_jsonl_events(session_path: Path) -> list[tuple[ToolEvent, str]]:
    """Parse Claude Code or Codex CLI JSONL logs into ordered ToolEvent objects.

    Returns a list of (ToolEvent, raw_unhydrated_output) tuples.
    """
    seen_uuids: set[str] = set()
    seen_call_ids: set[str] = set()
    seen_result_ids: set[str] = set()

    ordered_calls: list[ToolEvent] = []
    calls_by_id: dict[str, ToolEvent] = {}
    raw_outputs_by_id: dict[str, str] = {}
    synth_counter = 0

    with session_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue

            uuid = record.get("uuid")
            if isinstance(uuid, str) and uuid:
                if uuid in seen_uuids:
                    continue
                seen_uuids.add(uuid)

            timestamp = str(record.get("timestamp", ""))

            # 1. Claude Code message format
            message = record.get("message")
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "tool_use":
                            cid = str(block.get("id") or f"claude_{synth_counter}")
                            synth_counter += 1
                            if cid in seen_call_ids:
                                continue
                            seen_call_ids.add(cid)
                            ev = ToolEvent(
                                index=len(ordered_calls),
                                call_id=cid,
                                tool_name=str(block.get("name", "unknown")),
                                tool_input=block.get("input", {}),
                                timestamp=timestamp,
                            )
                            ordered_calls.append(ev)
                            calls_by_id[cid] = ev
                        elif btype == "tool_result":
                            cid = str(block.get("tool_use_id") or "")
                            if not cid or cid in seen_result_ids:
                                continue
                            seen_result_ids.add(cid)
                            out_text = _extract_claude_text(block.get("content", ""))
                            tool_use_meta = record.get("toolUseResult")
                            if isinstance(tool_use_meta, dict):
                                stderr = tool_use_meta.get("stderr")
                                if stderr and str(stderr) not in out_text:
                                    out_text = f"{out_text}\n{stderr}".strip()
                                if tool_use_meta.get("interrupted") and "interrupted" not in out_text.lower():
                                    out_text = f"{out_text}\n[interrupted]".strip()
                            ev = calls_by_id.get(cid)
                            if ev is None:
                                ev = ToolEvent(
                                    index=len(ordered_calls),
                                    call_id=cid,
                                    tool_name="unknown",
                                    tool_input={},
                                    timestamp=timestamp,
                                )
                                ordered_calls.append(ev)
                                calls_by_id[cid] = ev
                            ev.has_result = True
                            ev.explicit_is_error = bool(block.get("is_error", False))
                            raw_outputs_by_id[cid] = out_text
                continue

            # 2. Codex CLI format (response_item wrapper or direct item)
            rtype = record.get("type")
            payload = record.get("payload") if rtype == "response_item" and isinstance(record.get("payload"), dict) else record
            ptype = payload.get("type")

            if ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                cid = str(payload.get("call_id") or payload.get("id") or f"codex_{synth_counter}")
                synth_counter += 1
                if cid in seen_call_ids:
                    continue
                seen_call_ids.add(cid)
                name = str(payload.get("name") or ("shell" if ptype == "local_shell_call" else ptype))
                raw_args = payload.get("arguments")
                if raw_args is None:
                    raw_args = payload.get("input")
                if raw_args is None:
                    raw_args = payload.get("action", {})
                ev = ToolEvent(
                    index=len(ordered_calls),
                    call_id=cid,
                    tool_name=name,
                    tool_input=_parse_json_maybe(raw_args),
                    timestamp=timestamp,
                )
                ordered_calls.append(ev)
                calls_by_id[cid] = ev
            elif ptype in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                cid = str(payload.get("call_id") or payload.get("id") or "")
                if not cid or cid in seen_result_ids:
                    continue
                seen_result_ids.add(cid)
                out_text, exit_code = _parse_codex_output(payload.get("output", ""))
                ev = calls_by_id.get(cid)
                if ev is None:
                    ev = ToolEvent(
                        index=len(ordered_calls),
                        call_id=cid,
                        tool_name="unknown",
                        tool_input={},
                        timestamp=timestamp,
                    )
                    ordered_calls.append(ev)
                    calls_by_id[cid] = ev
                ev.has_result = True
                ev.exit_code = exit_code
                raw_outputs_by_id[cid] = out_text
            elif rtype == "item.completed" and isinstance(record.get("item"), dict):
                item = record["item"]
                if item.get("type") == "command_execution":
                    cid = str(item.get("id") or f"codex_cmd_{synth_counter}")
                    synth_counter += 1
                    if cid in seen_call_ids:
                        continue
                    seen_call_ids.add(cid)
                    seen_result_ids.add(cid)
                    exit_code = item.get("exit_code")
                    ev = ToolEvent(
                        index=len(ordered_calls),
                        call_id=cid,
                        tool_name="command_execution",
                        tool_input={"command": item.get("command", "")},
                        has_result=True,
                        exit_code=int(exit_code) if exit_code is not None else None,
                        timestamp=timestamp,
                    )
                    ordered_calls.append(ev)
                    calls_by_id[cid] = ev
                    raw_outputs_by_id[cid] = str(item.get("aggregated_output", ""))

    return [(ev, raw_outputs_by_id.get(ev.call_id, "")) for ev in ordered_calls]


def evaluate_events(
    parsed_events: list[tuple[ToolEvent, str]],
    session_path: Path,
    pattern_config: PatternConfig,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> list[ToolEvent]:
    """Hydrate sidecars, scrub noise/secrets, and classify failures & stalls."""
    evaluated: list[ToolEvent] = []
    prev_signature: tuple[str, str] | None = None
    consecutive_repeats = 0

    for ev, raw_output in parsed_events:
        if ev.has_result:
            display_out, full_for_match, sidecar_rel = hydrate_sidecar_output(
                raw_output, session_path, ev.call_id
            )
            ev.sidecar_path = sidecar_rel
            scrubbed_display = scrub_text(display_out)
            if max_output_chars > 0 and len(scrubbed_display) > max_output_chars and sidecar_rel is None:
                half = max_output_chars // 2
                omitted = len(scrubbed_display) - max_output_chars
                scrubbed_display = (
                    f"{scrubbed_display[:half]}\n"
                    f"... [truncated {omitted} chars] ...\n"
                    f"{scrubbed_display[-half:]}"
                )
            ev.output = scrubbed_display
        else:
            full_for_match = ""
            ev.output = "<no tool_result recorded>"

        reasons: list[str] = []
        if ev.explicit_is_error:
            reasons.append("explicit_is_error")
        if ev.exit_code is not None and ev.exit_code != 0:
            reasons.append(f"nonzero_exit_code:{ev.exit_code}")

        match_text = scrub_text(full_for_match)
        for pat in pattern_config.failure_patterns:
            if pat.regex.search(match_text):
                if pat.name not in reasons:
                    reasons.append(pat.name)
                if pat.category == "permission_denied":
                    ev.is_stall = True

        # Detect repeated identical tool calls
        sig = (ev.tool_name, _canonical_input(ev.tool_input))
        if sig == prev_signature:
            consecutive_repeats += 1
        else:
            prev_signature = sig
            consecutive_repeats = 1

        if consecutive_repeats >= pattern_config.repeat_threshold:
            ev.is_stall = True
            if "repeated_identical_call" not in reasons:
                reasons.append("repeated_identical_call")

        ev.failure_reasons = reasons
        ev.is_failure = bool(reasons)
        evaluated.append(ev)

    return evaluated


def segment_episodes(
    events: list[ToolEvent],
    session_file: str,
    role: str,
) -> list[Episode]:
    """Dynamic episode state machine.

    Opens on any failure/stall and closes after 2 consecutive successful tool calls
    (hard cap: 12 events per episode).
    """
    episodes: list[Episode] = []
    current: Episode | None = None
    consecutive_success = 0
    next_id = 1

    for ev in events:
        if current is None:
            if ev.is_failure:
                current = Episode(
                    episode_id=next_id,
                    session_file=session_file,
                    role=role,
                    close_reason="open",
                    events=[ev],
                )
                next_id += 1
                consecutive_success = 0
            continue

        if len(current.events) >= MAX_EPISODE_EVENTS:
            current.close_reason = "hard_cap_12"
            episodes.append(current)
            current = None
            consecutive_success = 0
            if ev.is_failure:
                current = Episode(
                    episode_id=next_id,
                    session_file=session_file,
                    role=role,
                    close_reason="open",
                    events=[ev],
                )
                next_id += 1
            continue

        current.events.append(ev)
        if ev.is_failure:
            consecutive_success = 0
        elif ev.has_result:
            consecutive_success += 1
            if consecutive_success >= CONSECUTIVE_SUCCESS_TO_CLOSE:
                current.close_reason = "recovered_2_success"
                episodes.append(current)
                current = None
                consecutive_success = 0

    if current is not None:
        current.close_reason = "unrecovered_eof"
        episodes.append(current)

    return episodes


def extract_golden_path(events: list[ToolEvent], session_file: str) -> GoldenPath | None:
    """For clean runs with zero errors/stalls, extract the final 5-8 successful tool calls."""
    if not events:
        return None
    if any(ev.is_failure for ev in events):
        return None
    successful = [ev for ev in events if ev.has_result and not ev.is_failure]
    if not successful:
        return None
    return GoldenPath(session_file=session_file, events=successful[-GOLDEN_PATH_MAX_EVENTS:])


def analyze_session(
    session_path: Path,
    role: str,
    pattern_config: PatternConfig,
    include_golden: bool = False,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> SessionDigest:
    """Parse and analyze a single JSONL session log."""
    parsed = parse_jsonl_events(session_path)
    events = evaluate_events(
        parsed,
        session_path=session_path,
        pattern_config=pattern_config,
        max_output_chars=max_output_chars,
    )
    session_label = str(session_path)
    episodes = segment_episodes(events, session_file=session_label, role=role)
    total_failures = sum(1 for ev in events if ev.is_failure)
    golden = None
    if include_golden and role in ("teacher", "default"):
        golden = extract_golden_path(events, session_file=session_label)

    return SessionDigest(
        session_file=session_label,
        role=role,
        total_events=len(events),
        total_failures=total_failures,
        episodes=episodes,
        golden_path=golden,
    )


def resolve_session_paths(inputs: list[str]) -> list[Path]:
    """Expand file or directory inputs into sorted .jsonl paths."""
    resolved: list[Path] = []
    seen: set[Path] = set()
    for raw in inputs:
        p = Path(raw)
        if p.is_dir():
            for child in sorted(p.rglob("*.jsonl")):
                r = child.resolve()
                if r not in seen:
                    seen.add(r)
                    resolved.append(r)
        elif p.is_file():
            r = p.resolve()
            if r not in seen:
                seen.add(r)
                resolved.append(r)
        else:
            raise FileNotFoundError(f"Session path not found: {raw}")
    return resolved


def discover_sessions(
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
    recent: int = 5,
) -> list[Path]:
    """Discover recent Claude Code and Codex CLI .jsonl sessions sorted by mtime desc."""
    roots = [
        claude_dir if claude_dir is not None else Path.home() / ".claude" / "projects",
        codex_dir if codex_dir is not None else Path.home() / ".codex" / "sessions",
    ]
    candidates: list[tuple[float, Path]] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for child in root.rglob("*.jsonl"):
            if not child.is_file():
                continue
            resolved = child.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            try:
                mtime = resolved.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, resolved))

    candidates.sort(key=lambda item: item[0], reverse=True)
    paths = [path for _, path in candidates]
    return paths[:recent] if recent > 0 else paths


def cluster_failures(digests: list[SessionDigest]) -> list[FailureCluster]:
    """Aggregate failure/stall events across sessions by (role, tool_name, reasons)."""
    buckets: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}
    for digest in digests:
        session_name = Path(digest.session_file).name
        for ep in digest.episodes:
            for ev in ep.events:
                if not ev.is_failure:
                    continue
                reasons_key = tuple(sorted(ev.failure_reasons))
                key = (ep.role, ev.tool_name, reasons_key)
                entry = buckets.get(key)
                if entry is None:
                    sample = scrub_text(_format_tool_input(ev.tool_input)).replace("\n", " ").strip()
                    if len(sample) > 120:
                        sample = sample[:117] + "..."
                    buckets[key] = {
                        "count": 1,
                        "sessions": {session_name},
                        "sample_input": sample,
                    }
                else:
                    entry["count"] += 1
                    entry["sessions"].add(session_name)

    clusters = [
        FailureCluster(
            role=role,
            tool_name=tool_name,
            failure_reasons=list(reasons_key),
            count=data["count"],
            sessions=sorted(data["sessions"]),
            sample_input=data["sample_input"],
        )
        for (role, tool_name, reasons_key), data in buckets.items()
    ]
    clusters.sort(key=lambda c: (-c.count, c.role, c.tool_name, c.failure_reasons))
    return clusters


def _format_tool_input(tool_input: Any) -> str:
    if isinstance(tool_input, dict):
        if "command" in tool_input:
            cmd = tool_input["command"]
            return " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        return json.dumps(tool_input, ensure_ascii=False)
    return str(tool_input)


def _render_episode_md(ep: Episode) -> str:
    lines: list[str] = [
        f"### Episode {ep.episode_id} (`{Path(ep.session_file).name}` | {len(ep.events)} events | `{ep.close_reason}`)",
        "",
    ]
    for ev in ep.events:
        status = "STALL" if ev.is_stall else ("FAIL" if ev.is_failure else "OK")
        reasons = f" ({', '.join(ev.failure_reasons)})" if ev.failure_reasons else ""
        inp_str = scrub_text(_format_tool_input(ev.tool_input))
        if len(inp_str) > 200:
            inp_str = inp_str[:197] + "..."
        lines.append(f"- **[{status}] #{ev.index} `{ev.tool_name}`**{reasons}: `{inp_str}`")
        if ev.output:
            indented = "\n".join(f"  > {ln}" for ln in ev.output.splitlines())
            lines.append(indented)
    lines.append("")
    return "\n".join(lines)


def _render_golden_md(gp: GoldenPath) -> str:
    lines: list[str] = [
        f"### Clean Run (`{Path(gp.session_file).name}` | final {len(gp.events)} successful calls)",
        "",
    ]
    for step_num, ev in enumerate(gp.events, start=1):
        inp_str = scrub_text(_format_tool_input(ev.tool_input))
        if len(inp_str) > 200:
            inp_str = inp_str[:197] + "..."
        lines.append(f"{step_num}. **`{ev.tool_name}`**: `{inp_str}`")
    lines.append("")
    return "\n".join(lines)


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("`", "'")


def render_markdown(
    digests: list[SessionDigest],
    has_role_split: bool,
    include_golden: bool,
) -> str:
    """Format extracted episodes, failure clusters, and golden paths as structured Markdown."""
    total_events = sum(d.total_events for d in digests)
    total_failures = sum(d.total_failures for d in digests)
    total_episodes = sum(len(d.episodes) for d in digests)
    total_golden = sum(1 for d in digests if d.golden_path is not None)
    clusters = cluster_failures(digests)

    parts: list[str] = [
        "# Session Distillation Digest",
        "",
        f"- **Sessions scanned:** {len(digests)}",
        f"- **Total tool events:** {total_events}",
        f"- **Detected failures/stalls:** {total_failures}",
        f"- **Extracted episodes:** {total_episodes}",
    ]
    if include_golden:
        parts.append(f"- **Golden paths:** {total_golden}")
    parts.append("")

    if clusters:
        parts.extend(
            [
                "## Failure & Stall Clusters",
                "",
                "| Role | Tool | Failure Signature | Count | Sessions | Sample Input |",
                "| :--- | :--- | :--- | ---: | :--- | :--- |",
            ]
        )
        for c in clusters:
            sigs = ", ".join(c.failure_reasons)
            sessions = ", ".join(c.sessions)
            parts.append(
                f"| `{_md_cell(c.role)}` | `{_md_cell(c.tool_name)}` | `{_md_cell(sigs)}` "
                f"| {c.count} | {_md_cell(sessions)} | `{_md_cell(c.sample_input)}` |"
            )
        parts.append("")

    if has_role_split:
        student_eps = [ep for d in digests if d.role == "student" for ep in d.episodes]
        teacher_eps = [ep for d in digests if d.role == "teacher" for ep in d.episodes]

        parts.append("## Student Stalls")
        parts.append("")
        if student_eps:
            for ep in student_eps:
                parts.append(_render_episode_md(ep))
        else:
            parts.append("_No student stall episodes detected._\n")

        parts.append("## Teacher Recoveries")
        parts.append("")
        if teacher_eps:
            for ep in teacher_eps:
                parts.append(_render_episode_md(ep))
        else:
            parts.append("_No teacher recovery episodes detected._\n")
    else:
        default_eps = [ep for d in digests for ep in d.episodes]
        parts.append("## Extracted Episodes")
        parts.append("")
        if default_eps:
            for ep in default_eps:
                parts.append(_render_episode_md(ep))
        else:
            parts.append("_No failure or stall episodes detected._\n")

    if include_golden:
        golden_paths = [d.golden_path for d in digests if d.golden_path is not None]
        parts.append("## Golden Paths")
        parts.append("")
        if golden_paths:
            for gp in golden_paths:
                parts.append(_render_golden_md(gp))
        else:
            parts.append("_No clean teacher runs with zero errors found._\n")

    return "\n".join(parts).rstrip() + "\n"


def render_json(digests: list[SessionDigest], has_role_split: bool, include_golden: bool) -> str:
    payload: dict[str, Any] = {
        "sessions": [
            {
                "session_file": d.session_file,
                "role": d.role,
                "total_events": d.total_events,
                "total_failures": d.total_failures,
            }
            for d in digests
        ],
        "failure_clusters": [asdict(c) for c in cluster_failures(digests)],
    }
    if has_role_split:
        payload["student_stalls"] = [
            asdict(ep) for d in digests if d.role == "student" for ep in d.episodes
        ]
        payload["teacher_recoveries"] = [
            asdict(ep) for d in digests if d.role == "teacher" for ep in d.episodes
        ]
    else:
        payload["episodes"] = [asdict(ep) for d in digests for ep in d.episodes]

    if include_golden:
        payload["golden_paths"] = [
            asdict(d.golden_path) for d in digests if d.golden_path is not None
        ]
    return json.dumps(payload, indent=2, ensure_ascii=False)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract recovery episodes, student stalls, and golden paths from Claude/Codex JSONL logs."
    )
    parser.add_argument(
        "sessions",
        nargs="*",
        help="Optional positional session .jsonl files or directories (used when --teacher/--student are omitted).",
    )
    parser.add_argument(
        "--teacher",
        action="append",
        default=[],
        help="Path to a teacher session .jsonl file or directory (repeatable).",
    )
    parser.add_argument(
        "--student",
        action="append",
        default=[],
        help="Path to a student session .jsonl file or directory (repeatable).",
    )
    parser.add_argument(
        "--include-golden",
        action="store_true",
        help="Extract final 5-8 successful tool calls from clean teacher runs with zero errors.",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Auto-discover recent Claude Code (~/.claude/projects) and Codex (~/.codex/sessions) logs.",
    )
    parser.add_argument(
        "--recent",
        type=int,
        default=5,
        help="Maximum number of recent logs to analyze with --discover (default: 5; 0 for all).",
    )
    parser.add_argument(
        "--claude-dir",
        type=Path,
        default=None,
        help="Override Claude projects root directory for --discover.",
    )
    parser.add_argument(
        "--codex-dir",
        type=Path,
        default=None,
        help="Override Codex sessions root directory for --discover.",
    )
    parser.add_argument(
        "--patterns",
        type=Path,
        default=None,
        help="Path to a custom patterns JSON file (defaults to patterns.json next to SKILL.md).",
    )
    parser.add_argument(
        "--fail-regex",
        action="append",
        default=[],
        help="Additional failure regex pattern to match against tool outputs (repeatable).",
    )
    parser.add_argument(
        "--max-output-chars",
        type=int,
        default=DEFAULT_MAX_OUTPUT_CHARS,
        help=f"Maximum characters per non-sidecar output snippet (default: {DEFAULT_MAX_OUTPUT_CHARS}).",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Optional output file path (defaults to stdout).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    has_role_split = bool(args.teacher or args.student)
    if not has_role_split and not args.sessions and not args.discover:
        parser.print_help(sys.stderr)
        return 2

    pattern_config = load_patterns(args.patterns, args.fail_regex)
    digests: list[SessionDigest] = []

    for path in resolve_session_paths(args.student):
        digests.append(
            analyze_session(
                path,
                role="student",
                pattern_config=pattern_config,
                include_golden=False,
                max_output_chars=args.max_output_chars,
            )
        )

    for path in resolve_session_paths(args.teacher):
        digests.append(
            analyze_session(
                path,
                role="teacher",
                pattern_config=pattern_config,
                include_golden=args.include_golden,
                max_output_chars=args.max_output_chars,
            )
        )

    if not has_role_split:
        extra_paths = resolve_session_paths(args.sessions) if args.sessions else []
        if args.discover:
            discovered = discover_sessions(
                claude_dir=args.claude_dir,
                codex_dir=args.codex_dir,
                recent=args.recent,
            )
            seen_extra = set(extra_paths)
            for p in discovered:
                if p not in seen_extra:
                    extra_paths.append(p)
                    seen_extra.add(p)
        for path in extra_paths:
            digests.append(
                analyze_session(
                    path,
                    role="default",
                    pattern_config=pattern_config,
                    include_golden=args.include_golden,
                    max_output_chars=args.max_output_chars,
                )
            )

    if args.format == "json":
        rendered = render_json(digests, has_role_split=has_role_split, include_golden=args.include_golden)
    else:
        rendered = render_markdown(digests, has_role_split=has_role_split, include_golden=args.include_golden)

    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
