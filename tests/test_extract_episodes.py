"""Unit tests for v2 hand-me-down-skills log parser and skill sync linter."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "hand-me-down"
SCRIPTS_DIR = SKILL_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import extract_episodes as ee  # noqa: E402
import sync_skill as ss  # noqa: E402


def _claude_tool_use(uuid: str, call_id: str, name: str, tool_input: dict) -> dict:
    return {
        "type": "assistant",
        "uuid": uuid,
        "timestamp": "2026-11-26T10:00:00Z",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": call_id, "name": name, "input": tool_input}
            ],
        },
    }


def _claude_tool_result(uuid: str, call_id: str, content: str, is_error: bool = False) -> dict:
    return {
        "type": "user",
        "uuid": uuid,
        "timestamp": "2026-11-26T10:00:01Z",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "is_error": is_error,
                    "content": content,
                }
            ],
        },
    }


def _codex_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "type": "response_item",
        "timestamp": "2026-11-26T10:00:00Z",
        "payload": {
            "type": "function_call",
            "call_id": call_id,
            "name": name,
            "arguments": json.dumps(arguments),
        },
    }


def _codex_output(call_id: str, output: str) -> dict:
    return {
        "type": "response_item",
        "timestamp": "2026-11-26T10:00:01Z",
        "payload": {
            "type": "function_call_output",
            "call_id": call_id,
            "output": output,
        },
    }


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


class TestExtractEpisodesV2(unittest.TestCase):
    def setUp(self) -> None:
        self.patterns = ee.load_patterns()

    def test_dynamic_episode_closes_after_two_consecutive_successes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "teacher.jsonl"
            records = [
                # Event 0: clean before failure
                _claude_tool_use("u1", "c0", "Read", {"file_path": "app.py"}),
                _claude_tool_result("u2", "c0", "ok"),
                # Event 1: failure opens episode
                _claude_tool_use("u3", "c1", "Bash", {"command": "pytest"}),
                _claude_tool_result("u4", "c1", "FAILED tests/test_app.py::test_x\nExit code: 1", is_error=True),
                # Event 2: 1 success (episode stays open)
                _claude_tool_use("u5", "c2", "Edit", {"file_path": "app.py"}),
                _claude_tool_result("u6", "c2", "updated"),
                # Event 3: second failure resets consecutive success counter
                _claude_tool_use("u7", "c3", "Bash", {"command": "ruff check ."}),
                _claude_tool_result("u8", "c3", "Found 2 errors.", is_error=False),
                # Event 4: 1st success after failure
                _claude_tool_use("u9", "c4", "Edit", {"file_path": "app.py"}),
                _claude_tool_result("u10", "c4", "fixed lint"),
                # Event 5: 2nd consecutive success -> closes episode
                _claude_tool_use("u11", "c5", "Bash", {"command": "pytest"}),
                _claude_tool_result("u12", "c5", "2 passed in 0.12s"),
                # Event 6: subsequent success stays outside episode
                _claude_tool_use("u13", "c6", "Bash", {"command": "git status"}),
                _claude_tool_result("u14", "c6", "nothing to commit"),
            ]
            _write_jsonl(log, records)

            digest = ee.analyze_session(log, role="teacher", pattern_config=self.patterns)
            self.assertEqual(len(digest.episodes), 1)
            ep = digest.episodes[0]
            self.assertEqual(ep.close_reason, "recovered_2_success")
            self.assertEqual([ev.call_id for ev in ep.events], ["c1", "c2", "c3", "c4", "c5"])

    def test_episode_hard_cap_12_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "loop.jsonl"
            records: list[dict] = []
            for i in range(15):
                records.append(_claude_tool_use(f"u{i*2}", f"c{i}", "Bash", {"command": f"cmd_{i}"}))
                records.append(_claude_tool_result(f"u{i*2+1}", f"c{i}", f"Traceback (most recent call last):\nValueError: err {i}", is_error=True))
            _write_jsonl(log, records)

            digest = ee.analyze_session(log, role="student", pattern_config=self.patterns)
            self.assertEqual(len(digest.episodes), 2)
            self.assertEqual(len(digest.episodes[0].events), 12)
            self.assertEqual(digest.episodes[0].close_reason, "hard_cap_12")
            self.assertEqual(len(digest.episodes[1].events), 3)
            self.assertEqual(digest.episodes[1].close_reason, "unrecovered_eof")

    def test_repeated_identical_tool_calls_trigger_stall_and_exit_zero_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "codex_student.jsonl"
            records = [
                _codex_call("c0", "shell", {"command": ["ls", "-la"]}),
                _codex_output("c0", "Exit code: 0\nWall time: 0.1s\nOutput:\nREADME.md"),
                # Identical repeated call -> stall!
                _codex_call("c1", "shell", {"command": ["ls", "-la"]}),
                _codex_output("c1", "Exit code: 0\nWall time: 0.1s\nOutput:\nREADME.md"),
                _codex_call("c2", "shell", {"command": ["pytest"]}),
                _codex_output("c2", "Exit code: 0\nOutput:\n1 passed"),
                _codex_call("c3", "shell", {"command": ["ruff", "check"]}),
                _codex_output("c3", "Exit code: 0\nOutput:\nAll checks passed!"),
            ]
            _write_jsonl(log, records)

            digest = ee.analyze_session(log, role="student", pattern_config=self.patterns)
            self.assertEqual(digest.total_failures, 1)
            self.assertEqual(len(digest.episodes), 1)
            self.assertTrue(digest.episodes[0].events[0].is_stall)
            self.assertIn("repeated_identical_call", digest.episodes[0].events[0].failure_reasons)

    def test_sidecar_hydration_head_20_tail_30_and_error_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            sidecar_dir = session_dir / "tool-results"
            sidecar_dir.mkdir(parents=True)

            # Build 70-line sidecar with an error in the middle (line 35)
            lines = [f"HEAD_LINE_{i:02d}" for i in range(1, 21)]
            lines.extend(f"MIDDLE_LINE_{i:02d}" for i in range(21, 41))
            lines[34] = "Traceback (most recent call last): KeyError: 'missing_key'"
            lines.extend(f"TAIL_LINE_{i:02d}" for i in range(41, 71))
            sidecar_file = sidecar_dir / "toolu_big.txt"
            sidecar_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            log = session_dir / "session.jsonl"
            records = [
                _claude_tool_use("u1", "toolu_big", "Bash", {"command": "python run.py"}),
                # Note is_error=False and only pointer stub in JSONL!
                _claude_tool_result(
                    "u2",
                    "toolu_big",
                    "Output too large. Full output saved to tool-results/toolu_big.txt",
                    is_error=False,
                ),
                _claude_tool_use("u3", "c2", "Edit", {"file_path": "run.py"}),
                _claude_tool_result("u4", "c2", "ok"),
                _claude_tool_use("u5", "c3", "Bash", {"command": "python run.py"}),
                _claude_tool_result("u6", "c3", "ok"),
            ]
            _write_jsonl(log, records)

            digest = ee.analyze_session(log, role="teacher", pattern_config=self.patterns)
            self.assertEqual(len(digest.episodes), 1)
            first_ev = digest.episodes[0].events[0]
            self.assertTrue(first_ev.is_failure)
            self.assertIn("python_traceback", first_ev.failure_reasons)
            self.assertEqual(first_ev.sidecar_path, "tool-results/toolu_big.txt")
            self.assertIn("HEAD_LINE_01", first_ev.output)
            self.assertIn("HEAD_LINE_20", first_ev.output)
            self.assertNotIn("MIDDLE_LINE_25", first_ev.output)
            self.assertIn("truncated 20 middle lines of 70", first_ev.output)
            self.assertIn("TAIL_LINE_41", first_ev.output)
            self.assertIn("TAIL_LINE_70", first_ev.output)

    def test_teacher_student_grouping_and_golden_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            student_log = tmp_path / "student.jsonl"
            teacher_recovery_log = tmp_path / "teacher_recovery.jsonl"
            teacher_clean_log = tmp_path / "teacher_clean.jsonl"

            _write_jsonl(
                student_log,
                [
                    _claude_tool_use("s1", "sc1", "Bash", {"command": "npm test"}),
                    _claude_tool_result("s2", "sc1", "permission denied: /usr/local/bin/node", is_error=True),
                ],
            )
            _write_jsonl(
                teacher_recovery_log,
                [
                    _claude_tool_use("t1", "tc1", "Bash", {"command": "pytest"}),
                    _claude_tool_result("t2", "tc1", "ModuleNotFoundError: No module named 'pkg'", is_error=True),
                    _claude_tool_use("t3", "tc2", "Bash", {"command": "PYTHONPATH=src pytest"}),
                    _claude_tool_result("t4", "tc2", "5 passed"),
                    _claude_tool_use("t5", "tc3", "Bash", {"command": "ruff check src"}),
                    _claude_tool_result("t6", "tc3", "All checks passed"),
                ],
            )
            clean_records: list[dict] = []
            for i in range(10):
                clean_records.append(_codex_call(f"g{i}", "shell", {"command": ["step", str(i)]}))
                clean_records.append(_codex_output(f"g{i}", f"Exit code: 0\nstep {i} ok"))
            _write_jsonl(teacher_clean_log, clean_records)

            out_file = tmp_path / "digest.md"
            rc = ee.main(
                [
                    "--student",
                    str(student_log),
                    "--teacher",
                    str(teacher_recovery_log),
                    "--teacher",
                    str(teacher_clean_log),
                    "--include-golden",
                    "-o",
                    str(out_file),
                ]
            )
            self.assertEqual(rc, 0)
            md = out_file.read_text(encoding="utf-8")
            self.assertIn("## Student Stalls", md)
            self.assertIn("## Teacher Recoveries", md)
            self.assertIn("## Golden Paths", md)
            self.assertIn("final 8 successful calls", md)
            self.assertNotIn("step 1", md)  # First 2 of 10 trimmed; final 8 kept
            self.assertIn("step 9", md)
            # Recovery teacher log had a failure so it should NOT appear in Golden Paths
            self.assertNotIn("teacher_recovery.jsonl", md.split("## Golden Paths")[1])

    def test_custom_patterns_and_fail_regex_override_and_dedup_scrubbing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            custom_patterns = tmp_path / "custom.json"
            custom_patterns.write_text(
                json.dumps({"failure_patterns": [{"name": "custom_boom", "regex": "BOOM_ERR"}]}),
                encoding="utf-8",
            )
            log = tmp_path / "log.jsonl"
            secret = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
            records = [
                _claude_tool_use("dup-uuid", "c1", "Bash", {"command": "echo hi"}),
                # Duplicate UUID should be deduplicated
                _claude_tool_use("dup-uuid", "c1", "Bash", {"command": "echo hi"}),
                _claude_tool_result("u2", "c1", f"BOOM_ERR with token {secret}"),
                _claude_tool_use("u3", "c2", "Bash", {"command": "echo next"}),
                _claude_tool_result("u4", "c2", "CLI_CUSTOM_HALT detected"),
            ]
            _write_jsonl(log, records)

            cfg = ee.load_patterns(custom_patterns, extra_fail_regexes=["CLI_CUSTOM_HALT"])
            digest = ee.analyze_session(log, role="default", pattern_config=cfg)
            self.assertEqual(digest.total_events, 2)
            self.assertEqual(digest.total_failures, 2)
            self.assertIn("custom_boom", digest.episodes[0].events[0].failure_reasons)
            self.assertIn("cli_fail_regex_0", digest.episodes[0].events[1].failure_reasons)
            self.assertNotIn(secret, digest.episodes[0].events[0].output)
            self.assertIn("[REDACTED_SECRET]", digest.episodes[0].events[0].output)

    def test_nested_session_stem_sidecar_and_persisted_output_small_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            nested_sidecar = session_dir / "abc-123" / "tool-results"
            nested_sidecar.mkdir(parents=True)
            (nested_sidecar / "toolu_small.txt").write_text(
                "line1\nAssertionError: expected 2 got 1\nline3\n",
                encoding="utf-8",
            )
            log = session_dir / "abc-123.jsonl"
            records = [
                _claude_tool_use("u1", "toolu_small", "Bash", {"command": "pytest"}),
                _claude_tool_result("u2", "toolu_small", "<persisted-output>Output saved</persisted-output>"),
            ]
            _write_jsonl(log, records)

            digest = ee.analyze_session(log, role="student", pattern_config=self.patterns)
            self.assertEqual(len(digest.episodes), 1)
            ev = digest.episodes[0].events[0]
            self.assertEqual(ev.sidecar_path, "abc-123/tool-results/toolu_small.txt")
            self.assertIn("AssertionError: expected 2 got 1", ev.output)
            self.assertNotIn("truncated", ev.output)

    def test_codex_variants_unpaired_call_and_json_cli_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log = tmp_path / "codex_mix.jsonl"
            records = [
                # JSON-wrapped function_call_output with non-zero metadata exit_code
                _codex_call("c1", "shell", {"command": "cargo test"}),
                _codex_output("c1", json.dumps({"output": "running 1 test", "metadata": {"exit_code": 101}})),
                # Unpaired custom_tool_call (should not increment consecutive_success)
                {
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call",
                        "call_id": "c2",
                        "name": "apply_patch",
                        "input": "*** Begin Patch",
                    },
                },
                # 1st success (item.completed command_execution)
                {
                    "type": "item.completed",
                    "item": {
                        "id": "c3",
                        "type": "command_execution",
                        "command": "cargo check",
                        "aggregated_output": "Finished dev",
                        "exit_code": 0,
                    },
                },
                # 2nd success (local_shell_call) -> closes episode
                {"type": "local_shell_call", "call_id": "c4", "action": {"command": ["cargo", "test"]}},
                {"type": "local_shell_call_output", "call_id": "c4", "output": "Exit code: 0\n1 passed"},
            ]
            _write_jsonl(log, records)

            out_json = tmp_path / "out.json"
            rc = ee.main(["--teacher", str(log), "--format", "json", "-o", str(out_json)])
            self.assertEqual(rc, 0)
            parsed = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed["teacher_recoveries"]), 1)
            ep = parsed["teacher_recoveries"][0]
            self.assertEqual(ep["close_reason"], "recovered_2_success")
            self.assertEqual([ev["call_id"] for ev in ep["events"]], ["c1", "c2", "c3", "c4"])
            self.assertIn("nonzero_exit_code:101", ep["events"][0]["failure_reasons"])

    def test_discover_sessions_orders_by_mtime_and_respects_recent_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            claude_dir = tmp_path / "claude_projects" / "projA"
            codex_dir = tmp_path / "codex_sessions" / "2026"
            claude_dir.mkdir(parents=True)
            codex_dir.mkdir(parents=True)

            old_log = _write_jsonl(
                claude_dir / "old.jsonl",
                [_claude_tool_use("u1", "c1", "Bash", {"command": "pytest"}), _claude_tool_result("u2", "c1", "1 passed")],
            )
            mid_log = _write_jsonl(
                codex_dir / "mid.jsonl",
                [_codex_call("c2", "shell", {"command": "ruff check"}), _codex_output("c2", "Exit code: 1\nFound 1 error.")],
            )
            new_log = _write_jsonl(
                claude_dir / "new.jsonl",
                [_claude_tool_use("u3", "c3", "Bash", {"command": "npm test"}), _claude_tool_result("u4", "c3", "2 passed")],
            )

            os.utime(old_log, (1000, 1000))
            os.utime(mid_log, (2000, 2000))
            os.utime(new_log, (3000, 3000))

            discovered = ee.discover_sessions(claude_dir=claude_dir.parent, codex_dir=codex_dir.parent, recent=2)
            self.assertEqual([p.name for p in discovered], ["new.jsonl", "mid.jsonl"])

            out_md = tmp_path / "discover.md"
            rc = ee.main(
                [
                    "--discover",
                    "--recent",
                    "2",
                    "--claude-dir",
                    str(claude_dir.parent),
                    "--codex-dir",
                    str(codex_dir.parent),
                    "--include-golden",
                    "-o",
                    str(out_md),
                ]
            )
            self.assertEqual(rc, 0)
            md = out_md.read_text(encoding="utf-8")
            self.assertIn("Sessions scanned:** 2", md)
            self.assertIn("new.jsonl", md)
            self.assertIn("mid.jsonl", md)
            self.assertNotIn("old.jsonl", md)

    def test_failure_clustering_aggregates_counts_across_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            s1 = _write_jsonl(
                tmp_path / "student1.jsonl",
                [
                    _claude_tool_use("u1", "c1", "Bash", {"command": "pytest tests/a.py"}),
                    _claude_tool_result("u2", "c1", "FAILED tests/a.py::test_1", is_error=True),
                    _claude_tool_use("u3", "c2", "Bash", {"command": "pytest tests/b.py"}),
                    _claude_tool_result("u4", "c2", "FAILED tests/b.py::test_2", is_error=True),
                ],
            )
            s2 = _write_jsonl(
                tmp_path / "student2.jsonl",
                [
                    _claude_tool_use("u5", "c3", "Bash", {"command": "pytest tests/c.py"}),
                    _claude_tool_result("u6", "c3", "FAILED tests/c.py::test_3", is_error=True),
                    _claude_tool_use("u7", "c4", "Read", {"file_path": "missing.txt"}),
                    _claude_tool_result("u8", "c4", "ENOENT: no such file", is_error=True),
                ],
            )

            out_md = tmp_path / "clusters.md"
            out_json = tmp_path / "clusters.json"
            self.assertEqual(ee.main(["--student", str(s1), "--student", str(s2), "-o", str(out_md)]), 0)
            self.assertEqual(ee.main(["--student", str(s1), "--student", str(s2), "--format", "json", "-o", str(out_json)]), 0)

            md = out_md.read_text(encoding="utf-8")
            self.assertIn("## Failure & Stall Clusters", md)
            data = json.loads(out_json.read_text(encoding="utf-8"))
            clusters = data["failure_clusters"]
            self.assertEqual(len(clusters), 2)
            self.assertEqual(clusters[0]["tool_name"], "Bash")
            self.assertEqual(clusters[0]["count"], 3)
            self.assertEqual(clusters[0]["sessions"], ["student1.jsonl", "student2.jsonl"])
            self.assertEqual(clusters[1]["tool_name"], "Read")
            self.assertEqual(clusters[1]["count"], 1)


class TestSyncSkillV2(unittest.TestCase):
    def test_repo_hand_me_down_skill_validates_and_dry_run_succeeds(self) -> None:
        res = ss.validate_skill_dir(SKILL_DIR)
        self.assertTrue(res.ok, f"Validation failed: {res.errors}")
        self.assertEqual(res.skill_name, "hand-me-down")
        self.assertLessEqual(res.trigger_total_chars, 1536)
        self.assertLess(res.body_lines, 500)
        self.assertEqual(ss.main(["--validate-only"]), 0)
        self.assertEqual(ss.main(["--dry-run"]), 0)

    def test_multiline_yaml_frontmatter_and_missing_skill_md(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            empty_dir = tmp_path / "hand-me-down"
            empty_dir.mkdir()
            self.assertFalse(ss.validate_skill_dir(empty_dir).ok)

            multi_dir = tmp_path / "my-skill"
            multi_dir.mkdir()
            (multi_dir / "SKILL.md").write_text(
                "---\n"
                "name: my-skill\n"
                "description: >\n"
                "  First sentence.\n"
                "  Second sentence.\n"
                "when_to_use: |\n"
                "  Line one\n"
                "  Line two\n"
                "---\n"
                "# Body\n",
                encoding="utf-8",
            )
            res = ss.validate_skill_dir(multi_dir)
            self.assertTrue(res.ok, res.errors)
            self.assertEqual(res.description_len, len("First sentence. Second sentence."))
            self.assertEqual(res.when_to_use_len, len("Line one\nLine two"))

    def test_validation_rejects_budget_and_name_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_dir = Path(tmp) / "wrong-name"
            bad_dir.mkdir()
            long_desc = "x" * 1540
            long_body = "\n".join(f"line {i}" for i in range(505))
            (bad_dir / "SKILL.md").write_text(
                f"---\nname: hand-me-down\ndescription: {long_desc}\n---\n{long_body}\n",
                encoding="utf-8",
            )
            res = ss.validate_skill_dir(bad_dir)
            self.assertFalse(res.ok)
            self.assertEqual(len(res.errors), 3)

    def test_sync_project_legacy_codex_and_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proj = tmp_path / "repo"
            home = tmp_path / "home"
            proj.mkdir()
            home.mkdir()

            dests = ss.compute_destinations(
                skill_name="hand-me-down",
                project=proj,
                legacy_codex=True,
                home_dir=home,
            )
            for dest in dests:
                ss.sync_to_destination(SKILL_DIR, dest, link=False, dry_run=False)

            self.assertTrue((proj / ".claude" / "skills" / "hand-me-down" / "SKILL.md").is_file())
            self.assertTrue((proj / ".agents" / "skills" / "hand-me-down" / "patterns.json").is_file())
            self.assertTrue((home / ".codex" / "skills" / "hand-me-down" / "scripts" / "extract_episodes.py").is_file())

            link_dest = tmp_path / "linked" / "hand-me-down"
            msg = ss.sync_to_destination(SKILL_DIR, link_dest, link=True, dry_run=False)
            self.assertTrue("symlink" in msg or "junction" in msg)
            self.assertTrue((link_dest / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
