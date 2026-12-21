"""Tests for cross-agent oneam handoff auto, adapters, PII redaction, and invariants."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from handoff_auto.adapters import AntigravityAdapter, CodexAdapter, register_adapter
from handoff_auto.adapters.antigravity import parse_workspace_uris
from handoff_auto.core import (
    HandoffTarget,
    IncompleteHandoffError,
    write_project_handoff,
    fit_handoff_to_budget,
    make_rig_generator,
    read_pending_archive,
    run_auto_handoff,
    run_prune_pending_archives,
    validate_handoff_completeness,
)
from handoff_auto.models import ArchiveResult, IdleSession, SessionAdapter, redact_text, truncate_utf8


def _write_oneam_env(home: Path, *, max_bytes: int = 8000) -> tuple[Path, Path, Path]:
    vault = home / "vault"
    scope = vault / "personal"
    (scope / "handoffs").mkdir(parents=True, exist_ok=True)
    (scope / "archive/handoffs").mkdir(parents=True, exist_ok=True)
    projects = home / "projects"
    demo = projects / "demo"
    (demo / "src").mkdir(parents=True, exist_ok=True)

    cfg_dir = home / ".config/oneam"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "root": str(vault),
                "default_scope": "personal",
                "projects_dir": str(projects),
                "handoff_max_bytes": max_bytes,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return vault, scope, demo


def _create_codex_db(
    codex_dir: Path,
    threads: list[tuple[str, str, str, int, int, str, int, str | None]],
) -> Path:
    codex_dir.mkdir(parents=True, exist_ok=True)
    db_path = codex_dir / "state_5.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                rollout_path TEXT NOT NULL,
                cwd TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0,
                archived_at INTEGER,
                title TEXT NOT NULL DEFAULT '',
                is_pinned INTEGER NOT NULL DEFAULT 0,
                attached_thread_parent_id TEXT
            )
            """
        )
        for row in threads:
            conn.execute(
                """
                INSERT INTO threads
                (id, rollout_path, cwd, updated_at, archived, title, is_pinned, attached_thread_parent_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _create_agy_summaries_db(
    db_path: Path,
    rows: list[tuple[str, str, str | None, int, int, str]],
) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT,
                workspace_uris TEXT,
                parent_conversation_id TEXT,
                not_fully_idle INTEGER,
                last_modified_time INTEGER,
                title TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


class HandoffAutoTests(unittest.TestCase):
    def test_same_day_handoff_uses_activity_not_generation_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "demo.md"
            target = HandoffTarget("demo", current, root / "archive", "demo-")
            archive = root / "archive/demo-2024-01-01.md"
            stamp = 1704110400.25  # 2024-01-01 12:00:00.250 UTC

            def write(label, ts):
                text = ("# Handoff: demo\n## Дата/ветка\n- 2024-01-01 main\n"
                        f"## Состояние сейчас\n- {label}\n## Принятые решения\n- Done\n"
                        "## В работе\n- Test\n## Ограничения/нельзя\n- None\n## Следующий шаг\n- Release\n")
                return write_project_handoff(target, text, max_bytes=8000, latest_activity=ts)

            self.assertGreater(write("current", stamp), 0)
            original = current.read_bytes()
            self.assertEqual(write("delayed", stamp - 0.1), 0)
            self.assertEqual(current.read_bytes(), original)
            self.assertIn("delayed", archive.read_text(encoding="utf8"))
            self.assertEqual(write("still older", stamp - 0.05), 0)
            self.assertGreater(write("newer", stamp + 0.1), 0)
            self.assertIn(b"newer", current.read_bytes())

            # A user edit invalidates the activity marker. Legacy files also use mtime.
            current.write_bytes(original.replace(b"current", b"manual"))
            os.utime(current, (stamp + 60, stamp + 60))
            self.assertEqual(write("before edit", stamp + 1), 0)
            self.assertIn(b"manual", current.read_bytes())
            marker = root / "demo.md.activity.json"
            marker.write_bytes(b"{")
            self.assertEqual(write("bad marker", stamp + 2), 0)
            marker.unlink()
            self.assertEqual(write("legacy", stamp + 3), 0)
            self.assertGreater(write("after edit", stamp + 61), 0)

            # A local date in the heading can already be tomorrow in UTC+3.
            current.unlink()
            before_midnight = stamp - 13 * 3600
            self.assertGreater(write("local midnight", before_midnight), 0)
            self.assertGreater(write("later", before_midnight + 1), 0)

    def test_archived_codex_continuation_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _, _, demo = _write_oneam_env(home)
            path = home / "rollout.jsonl"
            db = _create_codex_db(home / ".codex", [
                (key, str(path), str(demo), 120, 1, "old title", 0, None)
                for key in ("known", "unknown", "unchanged")
            ])
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE threads SET archived_at = 110")
                conn.execute("UPDATE threads SET archived_at = 120 WHERE id = 'unchanged'")
            conn.close()
            state = home / "state.json"
            state.write_text(json.dumps({"codex:known": 100, "codex:unchanged": 100}), encoding="utf8")
            adapter = CodexAdapter(home=home, env={})
            seen = []

            def message(ts, text, phase="final_answer"):
                return json.dumps({"timestamp": ts, "type": "response_item", "payload": {
                    "type": "message", "role": "assistant", "phase": phase, "content": text,
                }}) + "\n"

            def generate(*args):
                seen.append(args[2])
                return (f"# Handoff: demo\n## Дата/ветка\n- 2026-01-01 main Run {len(seen)}\n"
                        "## Состояние сейчас\n- Тесты прошли\n## Принятые решения\n- Проверить\n"
                        "## В работе\n- Проверка\n## Ограничения/нельзя\n- Нет\n## Следующий шаг\n- Релиз\n")

            def run():
                result = run_auto_handoff(home=home, adapters=[adapter], state_file=state,
                                          apply=True, generator=generate, now=4000, env={})
                self.assertEqual(result.errors, [])
                return result.handed_off

            path.write_text(message("1970-01-01T00:01:40.151Z", "previous") +
                            message(None, "undated") + message(130, "future"), encoding="utf8")
            self.assertEqual(run(), 0)
            with path.open("a", encoding="utf8") as out:
                out.write(message(111, "first result") + message(115, "progress" * 1500, "commentary")
                          + message(120.9, "latest result"))
            self.assertEqual(run(), 1)
            self.assertEqual(run(), 0)
            self.assertEqual(len(seen), 1)
            self.assertIn("first result", seen[0])
            self.assertIn("latest result", seen[0])
            for excluded in ("previous", "undated", "future", "old title", "progress"):
                self.assertNotIn(excluded, seen[0])
            cursor = json.loads(state.read_text())
            self.assertEqual(cursor["codex:known"], 120)
            self.assertNotIn("codex:unknown", cursor)
            self.assertEqual(cursor["codex:unchanged"], 100)
            # Simulate the newer manual plan existing before timestamp tracking.
            (home / "vault/personal/handoffs/demo.md.activity.json").unlink()
            with sqlite3.connect(db) as conn:
                self.assertEqual(conn.execute("SELECT archived_at FROM threads WHERE id='known'").fetchone(), (110,))
                conn.execute("UPDATE threads SET updated_at=130 WHERE id='known'")
                conn.execute("INSERT INTO threads (id, rollout_path, cwd, updated_at) VALUES (?, ?, ?, ?)",
                             ("mixed", str(home / "mixed.jsonl"), str(demo), 131))
                (home / "mixed.jsonl").write_text(message(131, "mixed result"), encoding="utf8")
            conn.close()
            self.assertEqual(run(), 1)
            self.assertIn("mixed result", seen[1])
            self.assertIn("future", seen[1])
            # This continuation dates to 1970, the current plan to 2026.
            archived = home / "vault/personal/archive/handoffs/demo-1970-01-01.md"
            self.assertIn("Run 2", archived.read_text(encoding="utf8"))
            current = home / "vault/personal/handoffs/demo.md"
            self.assertIn("Run 1", current.read_text(encoding="utf8"))
            self.assertFalse((home / "vault/personal/archive/handoffs/demo-2026-01-01.md").exists())
            self.assertNotIn("latest result", seen[1])
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE threads SET archived=0, updated_at=140 WHERE id='known'")
            conn.close()
            with path.open("a", encoding="utf8") as out:
                out.write(message(140, "reopened"))
            self.assertEqual(run(), 1)
            self.assertIn("reopened", seen[2])
            self.assertNotIn("future", seen[2])

            # A full batch must leave omitted threads for the next run.
            path.write_text(message(150, "x" * 1400), encoding="utf8")
            with sqlite3.connect(db) as conn:
                for i in range(10):
                    conn.execute("INSERT INTO threads (id, rollout_path, cwd, updated_at) VALUES (?, ?, ?, ?)",
                                 (f"batch{i}", str(path), str(demo), 150 + i))
            conn.close()
            self.assertEqual(run(), 1)
            cursor = json.loads(state.read_text())
            for i in range(10):
                self.assertEqual(f"codex:batch{i}" in cursor, f"batch{i}" in seen[-1])
            self.assertEqual(run(), 1)
            self.assertEqual(run(), 0)
            self.assertEqual(sum("codex:batch" in key for key in json.loads(state.read_text())), 10)

    def test_merge_antigravity_and_codex_into_single_project_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _vault, scope, demo = _write_oneam_env(home)
            now = 1_800_000_000.0
            old_ts = int(now - 3600)

            # Antigravity transcript (contains USER_INPUT, PLANNER_RESPONSE, and GENERIC tool output)
            agy_conv_id = "agy-conv-001"
            agy_brain = home / ".gemini/antigravity/brain"
            agy_log = agy_brain / agy_conv_id / ".system_generated/logs/transcript.jsonl"
            agy_log.parent.mkdir(parents=True, exist_ok=True)
            agy_log.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "USER_INPUT", "content": "Сделали миграцию БД", "created_at": old_ts}),
                        json.dumps({"type": "GENERIC", "content": "RAW_TOOL_DUMP_SHOULD_BE_STRIPPED", "created_at": old_ts + 1}),
                        json.dumps({"type": "PLANNER_RESPONSE", "content": "Миграция v2 проверена", "created_at": old_ts + 2}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            agy_db = _create_agy_summaries_db(
                home / ".gemini/antigravity/conversation_summaries.db",
                [(agy_conv_id, json.dumps([demo.as_uri()]), None, 0, old_ts + 2, "AGY task")],
            )

            rpc_calls: list[tuple[str, dict]] = []

            def fake_rpc(method: str, body: dict) -> dict:
                rpc_calls.append((method, body))
                if method == "ListConversations":
                    return {
                        "conversations": [
                            {
                                "id": agy_conv_id,
                                "state": {"runState": "RUN_STATE_IDLE", "summary": "AGY task"},
                                "annotations": {"archived": False, "pinned": False},
                                "metadata": {},
                            }
                        ]
                    }
                if method == "UpdateConversation":
                    return {"id": body["conversationId"], "annotations": body["annotations"]}
                raise AssertionError(f"unexpected RPC {method}")

            # Codex rollout in subdirectory demo/src
            codex_id = "codex-thread-001"
            rollout = home / ".codex/sessions/rollout-1.jsonl"
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_text(
                "\n".join(
                    [
                        json.dumps({
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "developer",
                                "content": [{"type": "input_text", "text": "DEV_PROMPT_STRIP"}],
                            },
                        }),
                        json.dumps({
                            "type": "response_item",
                            "payload": {
                                "type": "custom_tool_call_output",
                                "output": "TOOL_OUTPUT_STRIP",
                            },
                        }),
                        json.dumps({
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "Добавь тесты API"}],
                            },
                        }),
                        json.dumps({
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "Тесты API проходят 12/12"}],
                            },
                        }),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            codex_db = _create_codex_db(
                home / ".codex",
                [(codex_id, str(rollout), str(demo / "src"), old_ts + 100, 0, "Codex task", 0, None)],
            )

            seen_digests: list[str] = []

            def fake_gen(slug: str, old: str | None, digest: str, max_bytes: int, latest: float | None) -> str:
                seen_digests.append(digest)
                return (
                    f"# Handoff: {slug}\n\n"
                    "## Дата/ветка\n- 2026-12-12, main\n\n"
                    "## Состояние сейчас\n- Миграция v2 и тесты API 12/12\n\n"
                    "## Принятые решения\n- Миграция вынесена в отдельный шаг\n\n"
                    "## В работе\n- Готово\n\n"
                    "## Ограничения/нельзя\n- Нет\n\n"
                    "## Следующий шаг\n- Релиз\n"
                )

            agy_adapter = AntigravityAdapter(home=home, brain_dir=agy_brain, summaries_db=agy_db, rpc_caller=fake_rpc)
            codex_adapter = CodexAdapter(home=home, db_path=codex_db)

            report = run_auto_handoff(
                idle_minutes=30,
                apply=True,
                adapters=[agy_adapter, codex_adapter],
                generator=fake_gen,
                home=home,
                now=now,
            )

            self.assertEqual(report.errors, [])
            self.assertEqual(report.handed_off, 1)
            self.assertEqual(report.archived, 2)
            self.assertEqual(len(seen_digests), 1)
            digest = seen_digests[0]
            self.assertIn("[antigravity]", digest)
            self.assertIn("[codex]", digest)
            self.assertIn("Миграция v2 проверена", digest)
            self.assertIn("Тесты API проходят 12/12", digest)
            self.assertNotIn("RAW_TOOL_DUMP_SHOULD_BE_STRIPPED", digest)
            self.assertNotIn("DEV_PROMPT_STRIP", digest)
            self.assertNotIn("TOOL_OUTPUT_STRIP", digest)

            handoff_file = scope / "handoffs/demo.md"
            self.assertTrue(handoff_file.is_file())
            self.assertIn("Миграция v2 и тесты API 12/12", handoff_file.read_text(encoding="utf-8"))

            # Antigravity RPC archive called
            self.assertIn(
                ("UpdateConversation", {"conversationId": agy_conv_id, "annotations": {"archived": True}}),
                rpc_calls,
            )
            # Codex SQLite archived=1 and archived_at set
            conn = sqlite3.connect(str(codex_db))
            try:
                archived, archived_at = conn.execute(
                    "SELECT archived, archived_at FROM threads WHERE id = ?", (codex_id,)
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(archived, 1)
            self.assertIsNotNone(archived_at)

    def test_pii_and_secrets_redacted_before_llm_and_in_output(self) -> None:
        fake_gh_token = "ghp_" + "1234567890abcdefghij123456"
        raw = (
            "Заявитель: Иванов Иван Иванович, email ivan@example.com, тел +7 (999) 123-45-67, "
            f"СНИЛС 123-456-789 01, ИНН 7707083893, токен {fake_gh_token}, "
            "Bearer abcdefghijklmnopqrstuvwxyz123456, --api-key supersecretvalue123"
        )
        redacted = redact_text(raw)
        for leaked in (
            "Иванов Иван",
            "ivan@example.com",
            "999",
            "123-456-789 01",
            "7707083893",
            fake_gh_token,
            "abcdefghijklmnopqrstuvwxyz",
            "supersecretvalue123",
        ):
            self.assertNotIn(leaked, redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_byte_limit_and_archive_appending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _vault, scope, demo = _write_oneam_env(home, max_bytes=300)
            handoff_path = scope / "handoffs/demo.md"
            handoff_path.write_text("# Handoff: demo\n\n## Дата/ветка\n- 2026-12-10\nСтарая версия 1\n", encoding="utf-8")

            now = 1_800_000_000.0
            os.utime(handoff_path, (now - 5000, now - 5000))
            rollout = home / ".codex/sessions/r.jsonl"
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_text(
                json.dumps({
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": "Проверка лимита"},
                }) + "\n",
                encoding="utf-8",
            )
            codex_db = _create_codex_db(
                home / ".codex",
                [("t1", str(rollout), str(demo), int(now - 4000), 0, "limit test", 0, None)],
            )
            adapter = CodexAdapter(home=home, db_path=codex_db)

            oversized_gen = lambda *_: (
                "# Handoff: demo\n\n"
                "## Дата/ветка\n- 2026-12-12\n\n"
                "## Состояние сейчас\n- " + ("Кириллица и детали проекта. " * 40) + "\n\n"
                "## Принятые решения\n- OK\n\n"
                "## В работе\n- OK\n\n"
                "## Ограничения/нельзя\n- Нет\n\n"
                "## Следующий шаг\n- Релиз\n"
            )

            rep1 = run_auto_handoff(
                idle_minutes=30,
                apply=True,
                no_archive=True,
                adapters=[adapter],
                generator=oversized_gen,
                home=home,
                now=now,
            )
            self.assertEqual(rep1.errors, [])
            self.assertEqual(rep1.handed_off, 1)
            written = handoff_path.read_bytes()
            self.assertLessEqual(len(written), 300)
            written.decode("utf-8")  # valid UTF-8, no broken multibyte chars

            archive_file = scope / "archive/handoffs/demo-2026-12-10.md"
            self.assertTrue(archive_file.is_file())
            self.assertIn("Старая версия 1", archive_file.read_text(encoding="utf-8"))

            # Second update on the same dated handoff appends to archive rather than overwriting
            handoff_path.write_text("# Handoff: demo\n\n## Дата/ветка\n- 2026-12-10\nСтарая версия 2\n", encoding="utf-8")
            os.utime(handoff_path, (now - 3500, now - 3500))
            conn = sqlite3.connect(str(codex_db))
            try:
                conn.execute("UPDATE threads SET updated_at = ? WHERE id = 't1'", (int(now - 3000),))
                conn.commit()
            finally:
                conn.close()

            rep2 = run_auto_handoff(
                idle_minutes=30,
                apply=True,
                no_archive=True,
                adapters=[adapter],
                generator=oversized_gen,
                home=home,
                now=now,
            )
            self.assertEqual(rep2.errors, [])
            archived_text = archive_file.read_text(encoding="utf-8")
            self.assertIn("Старая версия 1", archived_text)
            self.assertIn("Старая версия 2", archived_text)
            self.assertIn("---", archived_text)

    def test_no_archive_when_handoff_generation_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _vault, _scope, demo = _write_oneam_env(home)
            now = 1_800_000_000.0
            rollout = home / ".codex/sessions/r.jsonl"
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_text(
                json.dumps({
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": "Важная сессия"},
                }) + "\n",
                encoding="utf-8",
            )
            codex_db = _create_codex_db(
                home / ".codex",
                [("t-err", str(rollout), str(demo), int(now - 4000), 0, "err test", 0, None)],
            )
            adapter = CodexAdapter(home=home, db_path=codex_db)

            def failing_gen(*_args):
                raise RuntimeError("rig LLM unreachable")

            report = run_auto_handoff(
                idle_minutes=30,
                apply=True,
                adapters=[adapter],
                generator=failing_gen,
                home=home,
                now=now,
            )

            self.assertEqual(report.handed_off, 0)
            self.assertEqual(report.archived, 0)
            self.assertEqual(len(report.errors), 1)
            self.assertEqual(report.errors[0]["stage"], "handoff")

            # Verify Codex thread is STILL unarchived
            conn = sqlite3.connect(str(codex_db))
            try:
                (archived,) = conn.execute("SELECT archived FROM threads WHERE id = 't-err'").fetchone()
            finally:
                conn.close()
            self.assertEqual(archived, 0)

    def test_idempotency_dry_run_and_custom_adapter(self) -> None:
        class DummyOpenCodeAdapter(SessionAdapter):
            name = "opencode"

            def __init__(self, cwd: str, ts: float) -> None:
                self._cwd = cwd
                self._ts = ts
                self.archived_ids: list[str] = []

            def is_available(self) -> bool:
                return True

            def list_idle_sessions(self, idle_minutes: int = 30, *, now: float | None = None) -> list[IdleSession]:
                return [
                    IdleSession(
                        adapter=self.name,
                        session_id="oc-1",
                        cwd=self._cwd,
                        updated_at=self._ts,
                        title="OpenCode session",
                    )
                ]

            def extract_digest(self, session: IdleSession, *, max_chars: int = 10000) -> str:
                return "user: Сделали интеграцию OpenCode\nassistant: Проверено\n"

            def archive_session(self, session: IdleSession) -> ArchiveResult:
                self.archived_ids.append(session.session_id)
                return ArchiveResult(archived=True)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _vault, _scope, demo = _write_oneam_env(home)
            now = 1_800_000_000.0
            dummy = DummyOpenCodeAdapter(str(demo), now - 5000)

            # Dry-run does not archive or write
            dry = run_auto_handoff(idle_minutes=30, apply=False, adapters=[dummy], home=home, now=now)
            self.assertEqual(dry.mode, "dry-run")
            self.assertEqual(dry.handed_off, 0)
            self.assertEqual(dummy.archived_ids, [])
            self.assertEqual(len(dry.projects), 1)

            # Apply writes handoff and archives
            gen = lambda slug, *_: (
                f"# Handoff: {slug}\n\n"
                "## Дата/ветка\n- 2026-12-12\n\n"
                "## Состояние сейчас\n- Интеграция OpenCode готова\n\n"
                "## Принятые решения\n- Адаптер зарегистрирован стандартно\n\n"
                "## В работе\n- Нет\n\n"
                "## Ограничения/нельзя\n- Нет\n\n"
                "## Следующий шаг\n- Проверка в бою\n"
            )
            applied = run_auto_handoff(
                idle_minutes=30, apply=True, adapters=[dummy], generator=gen, home=home, now=now
            )
            self.assertEqual(applied.handed_off, 1)
            self.assertEqual(applied.archived, 1)
            self.assertEqual(dummy.archived_ids, ["oc-1"])

            # Second run with same timestamp is skipped as already_handed_off
            again = run_auto_handoff(
                idle_minutes=30, apply=True, adapters=[dummy], generator=gen, home=home, now=now
            )
            self.assertEqual(again.handed_off, 0)
            self.assertEqual(again.skipped_counts.get("already_handed_off"), 1)

    def test_windows_file_uri_and_truncate_utf8(self) -> None:
        uris = parse_workspace_uris(json.dumps(["file:///C:/Users/dev/projects/1c-app"]))
        self.assertEqual(uris, ["C:/Users/dev/projects/1c-app"])
        truncated = truncate_utf8("Привет мир!", 10)
        self.assertLessEqual(len(truncated.encode("utf-8")), 10)
        truncated.encode("utf-8").decode("utf-8")

    def test_windows_extended_length_path_matching(self) -> None:
        from handoff_auto.core import load_auto_config, resolve_session_slug
        from handoff_auto.models import strip_win_extended_prefix

        self.assertEqual(strip_win_extended_prefix(r"\\?\C:\Projects\demo"), r"C:\Projects\demo")
        self.assertEqual(strip_win_extended_prefix(r"\\?\UNC\server\share\dir"), r"\\server\share\dir")
        self.assertEqual(strip_win_extended_prefix("//?/C:/Projects/app"), "C:/Projects/app")
        self.assertEqual(strip_win_extended_prefix("/home/user/projects/app"), "/home/user/projects/app")

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _, _, demo = _write_oneam_env(home)
            cfg = load_auto_config(home=home)
            ext_cwd = f"\\\\?\\{demo.resolve()}" if os.name == "nt" else f"//?/{demo.resolve()}"
            sess = IdleSession(
                adapter="codex",
                session_id="cx-win-ext",
                cwd=ext_cwd,
                updated_at=1_700_000_000.0,
            )
            self.assertEqual(resolve_session_slug(sess, cfg), "demo")

    def test_cli_handoff_auto_and_adapters_isolated_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_oneam_env(home)
            env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
            env.pop("ANTIGRAVITY_LS_ADDRESS", None)
            env.pop("ANTIGRAVITY_CSRF_TOKEN", None)

            res_adapters = subprocess.run(
                [sys.executable, str(REPO / "bin/oneam"), "handoff", "adapters", "--json"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(res_adapters.returncode, 0, res_adapters.stderr)
            data = json.loads(res_adapters.stdout)
            names = [item["name"] for item in data["adapters"]]
            self.assertIn("antigravity", names)
            self.assertIn("codex", names)

            res_auto = subprocess.run(
                [sys.executable, str(REPO / "bin/oneam"), "handoff", "auto", "--dry-run", "--json"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(res_auto.returncode, 0, res_auto.stderr)
            auto_data = json.loads(res_auto.stdout)
            self.assertTrue(auto_data["ok"])
            self.assertEqual(auto_data["mode"], "dry-run")

    def test_antigravity_non_rpc_skips_fts_archived_and_defers_to_pending_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _vault, scope, demo = _write_oneam_env(home)
            now = 1_800_000_000.0
            old_ts = int(now - 3600)

            agy_brain = home / ".gemini/antigravity/brain"
            for cid, text in (
                ("conv-idle-1", "Сделали кеш запросов"),
                ("conv-archived-1", "Старый архивный чат"),
                ("conv-running-1", "Активно работающий чат"),
            ):
                log_path = agy_brain / cid / ".system_generated/logs/transcript.jsonl"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(
                    json.dumps({"type": "USER_INPUT", "content": text, "created_at": old_ts}) + "\n"
                    + json.dumps({"type": "PLANNER_RESPONSE", "content": f"Готово: {text}", "created_at": old_ts + 5}) + "\n",
                    encoding="utf-8",
                )

            db_path = home / ".gemini/antigravity/conversation_summaries.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        workspace_uris TEXT,
                        parent_conversation_id TEXT,
                        not_fully_idle INTEGER,
                        last_modified_time INTEGER,
                        title TEXT,
                        status TEXT,
                        killed INTEGER DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE conversations_fts (
                        conversation_id TEXT,
                        chunk_index INTEGER,
                        archived INTEGER
                    )
                    """
                )
                conn.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("conv-idle-1", json.dumps([demo.as_uri()]), None, 0, old_ts + 5, "Idle task", "CASCADE_RUN_STATUS_IDLE", 0),
                        ("conv-archived-1", json.dumps([demo.as_uri()]), None, 0, old_ts + 5, "Old archived", "CASCADE_RUN_STATUS_IDLE", 0),
                        ("conv-running-1", json.dumps([demo.as_uri()]), None, 0, old_ts + 5, "Running task", "CASCADE_RUN_STATUS_RUNNING", 0),
                    ],
                )
                conn.executemany(
                    "INSERT INTO conversations_fts VALUES (?, ?, ?)",
                    [
                        ("conv-idle-1", -1, 0),
                        ("conv-archived-1", 0, 0),
                        ("conv-archived-1", -1, 1),
                        ("conv-running-1", -1, 0),
                    ],
                )
                conn.commit()
            finally:
                conn.close()

            agy_adapter = AntigravityAdapter(home=home, brain_dir=agy_brain, summaries_db=db_path, env={})

            def fake_gen(slug: str, old: str | None, digest: str, max_bytes: int, latest: float | None) -> str:
                return (
                    f"# Handoff: {slug}\n\n"
                    "## Дата/ветка\n- 2026-12-14, main\n\n"
                    "## Состояние сейчас\n- Кеш запросов добавлен\n\n"
                    "## Принятые решения\n- Использован LRU-кеш из-за предсказуемого лимита памяти\n\n"
                    "## В работе\n- Готово\n\n"
                    "## Ограничения/нельзя\n- Нет\n\n"
                    f"## Следующий шаг\n- Проверить лог `log/{slug}.md`\n"
                )

            pending_file = home / ".local/state/oneam/pending-archive.json"
            report = run_auto_handoff(
                idle_minutes=30,
                apply=True,
                adapters=[agy_adapter],
                generator=fake_gen,
                home=home,
                pending_archive_file=pending_file,
                now=now,
            )

            self.assertEqual(report.errors, [])
            self.assertEqual(report.sessions_found, 1)
            self.assertEqual(report.handed_off, 1)
            self.assertEqual(report.archived, 0)
            self.assertEqual(report.deferred, 1)

            entries = read_pending_archive(pending_file)
            self.assertIn("antigravity:conv-idle-1", entries)
            self.assertEqual(entries["antigravity:conv-idle-1"]["project"], "demo")
            self.assertEqual(entries["antigravity:conv-idle-1"]["handed_off_at"], float(old_ts + 5))

            # Level-2 append-only log must be created
            log_file = scope / "log/demo.md"
            self.assertTrue(log_file.is_file())
            log_text = log_file.read_text(encoding="utf-8")
            self.assertIn("# Лог сессий: demo", log_text)
            self.assertIn("antigravity:conv-idle-1", log_text)
            self.assertIn("LRU-кеш", log_text)

            config = home / ".config/oneam/config.json"
            data = json.loads(config.read_text(encoding="utf8"))
            data["antigravity_local_only"] = True
            config.write_text(json.dumps(data), encoding="utf8")
            before = pending_file.read_bytes()
            calls = []
            local = AntigravityAdapter(home=home, rpc_caller=lambda *args: calls.append(args))
            self.assertFalse(local.has_rpc())
            result = run_auto_handoff(home=home, adapters=[local], apply=True, generator=fake_gen,
                                      state_file=home / "local-state.json", pending_archive_file=pending_file, now=now)
            self.assertEqual(result.errors, [])
            self.assertEqual((result.handed_off, result.archived, result.deferred), (1, 0, 0))
            prune = run_prune_pending_archives(home=home, adapters=[local], pending_archive_file=pending_file)
            self.assertEqual(prune.items[0]["reason"], "local_only")
            self.assertEqual(pending_file.read_bytes(), before)
            self.assertEqual(calls, [])

    def test_handoff_prune_archives_idle_and_skips_reopened(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_oneam_env(home)
            pending_file = home / ".local/state/oneam/pending-archive.json"
            handed_off_at = 1_800_000_000.0
            pending_file.parent.mkdir(parents=True, exist_ok=True)
            pending_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "entries": {
                            "antigravity:conv-idle": {
                                "adapter": "antigravity",
                                "session_id": "conv-idle",
                                "project": "demo",
                                "handed_off_at": handed_off_at,
                                "queued_at": handed_off_at + 10,
                                "title": "Idle chat",
                            },
                            "antigravity:conv-reopened": {
                                "adapter": "antigravity",
                                "session_id": "conv-reopened",
                                "project": "demo",
                                "handed_off_at": handed_off_at,
                                "queued_at": handed_off_at + 10,
                                "title": "Reopened chat",
                            },
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            archived_calls: list[str] = []

            def fake_rpc(method: str, body: dict) -> dict:
                if method == "ListConversations":
                    return {
                        "conversations": [
                            {
                                "id": "conv-idle",
                                "state": {"runState": "RUN_STATE_IDLE", "updateTime": handed_off_at},
                                "annotations": {"archived": False, "pinned": False},
                            },
                            {
                                "id": "conv-reopened",
                                "state": {"runState": "RUN_STATE_IDLE", "updateTime": handed_off_at + 120},
                                "annotations": {"archived": False, "pinned": False},
                            },
                        ]
                    }
                if method == "UpdateConversation":
                    archived_calls.append(body["conversationId"])
                    return {"id": body["conversationId"], "annotations": body["annotations"]}
                raise AssertionError(f"unexpected RPC {method}")

            agy_adapter = AntigravityAdapter(
                home=home,
                brain_dir=home / ".gemini/antigravity/brain",
                summaries_db=home / ".gemini/antigravity/conversation_summaries.db",
                rpc_caller=fake_rpc,
            )

            dry_report = run_prune_pending_archives(
                dry_run=True,
                adapters=[agy_adapter],
                home=home,
                pending_archive_file=pending_file,
            )
            self.assertEqual(dry_report.archived, 1)
            self.assertEqual(dry_report.skipped_reopened, 1)
            self.assertEqual(archived_calls, [])
            self.assertEqual(len(read_pending_archive(pending_file)), 2)

            report = run_prune_pending_archives(
                dry_run=False,
                adapters=[agy_adapter],
                home=home,
                pending_archive_file=pending_file,
            )
            self.assertEqual(report.errors, [])
            self.assertEqual(report.archived, 1)
            self.assertEqual(report.skipped_reopened, 1)
            self.assertEqual(report.remaining, 0)
            self.assertEqual(archived_calls, ["conv-idle"])
            self.assertEqual(read_pending_archive(pending_file), {})

    def test_level2_log_is_append_only_and_redacts_secrets(self) -> None:
        class _DummyAdapter(SessionAdapter):
            name = "dummy"

            def __init__(self, sessions: list[IdleSession]) -> None:
                self._sessions = sessions

            def is_available(self) -> bool:
                return True

            def list_idle_sessions(self, idle_minutes: int = 30, *, now: float | None = None) -> list[IdleSession]:
                return list(self._sessions)

            def extract_digest(self, session: IdleSession, *, max_chars: int = 10000) -> str:
                return f"user: work on {session.session_id}"

            def archive_session(self, session: IdleSession) -> ArchiveResult:
                return ArchiveResult(archived=True)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _vault, scope, demo = _write_oneam_env(home)
            now = 1_800_000_000.0

            def fake_gen_1(slug: str, old: str | None, digest: str, max_bytes: int, latest: float | None) -> str:
                return (
                    f"# Handoff: {slug}\n\n"
                    "## Дата/ветка\n- 2026-12-14\n\n"
                    "## Состояние сейчас\n- Первый релиз, токен --token super_secret_999\n\n"
                    "## Принятые решения\n- Выбор SQLite для простоты\n\n"
                    "## В работе\n- Подготовка второго этапа\n\n"
                    "## Ограничения/нельзя\n- Не хранить токены\n\n"
                    "## Следующий шаг\n- Второй этап\n"
                )

            def fake_gen_2(slug: str, old: str | None, digest: str, max_bytes: int, latest: float | None) -> str:
                return (
                    f"# Handoff: {slug}\n\n"
                    "## Дата/ветка\n- 2026-12-15\n\n"
                    "## Состояние сейчас\n- Второй релиз готов\n\n"
                    "## Принятые решения\n- Добавлен append-only лог\n\n"
                    "## В работе\n- Нет\n\n"
                    "## Ограничения/нельзя\n- Не перезаписывать лог\n\n"
                    "## Следующий шаг\n- Мониторинг\n"
                )

            run_auto_handoff(
                apply=True,
                adapters=[_DummyAdapter([IdleSession("dummy", "s1", str(demo), now - 3600, "First")])],
                generator=fake_gen_1,
                home=home,
                now=now,
            )
            run_auto_handoff(
                apply=True,
                adapters=[_DummyAdapter([IdleSession("dummy", "s2", str(demo), now - 1800, "Second")])],
                generator=fake_gen_2,
                home=home,
                now=now + 600,
            )

            log_text = (scope / "log/demo.md").read_text(encoding="utf-8")
            self.assertEqual(log_text.count("# Лог сессий: demo"), 1)
            self.assertIn("dummy:s1", log_text)
            self.assertIn("dummy:s2", log_text)
            self.assertIn("Выбор SQLite", log_text)
            self.assertIn("Добавлен append-only лог", log_text)
            self.assertNotIn("super_secret_999", log_text)
            self.assertIn("[REDACTED]", log_text)

    def test_incomplete_or_truncated_handoff_does_not_overwrite_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _vault, scope, demo = _write_oneam_env(home)
            now = 1_800_000_000.0
            handoff_path = scope / "handoffs/demo.md"
            original_handoff = (
                "# Handoff: demo\n\n"
                "## Дата/ветка\n- 2026-12-13, main\n\n"
                "## Состояние сейчас\n- Валидная предыдущая версия\n\n"
                "## Принятые решения\n- Сохранять консистентность\n\n"
                "## В работе\n- Релиз\n\n"
                "## Ограничения/нельзя\n- Не затирать валидный handoff\n\n"
                "## Следующий шаг\n- Продолжить работу\n"
            )
            handoff_path.write_text(original_handoff, encoding="utf-8")

            rollout = home / ".codex/sessions/r-trunc.jsonl"
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_text(
                json.dumps({
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": "Обнови handoff"},
                }) + "\n",
                encoding="utf-8",
            )
            codex_db = _create_codex_db(
                home / ".codex",
                [("t-trunc", str(rollout), str(demo), int(now - 4000), 0, "trunc test", 0, None)],
            )
            adapter = CodexAdapter(home=home, db_path=codex_db)

            # Truncated LLM output missing ## Ограничения/нельзя and ## Следующий шаг
            def truncated_gen(slug: str, old: str | None, digest: str, max_bytes: int, latest: float | None) -> str:
                return (
                    f"# Handoff: {slug}\n\n"
                    "## Дата/ветка\n- 2026-12-14, main\n\n"
                    "## Состояние сейчас\n- Всё работает\n\n"
                    "## Принятые решения\n- Оставили прежнюю схему\n\n"
                    "## В работе\n- Обрыв на полуслове инференс-в"
                )

            report = run_auto_handoff(
                idle_minutes=30,
                apply=True,
                adapters=[adapter],
                generator=truncated_gen,
                home=home,
                now=now,
            )

            self.assertEqual(report.handed_off, 0)
            self.assertEqual(report.archived, 0)
            self.assertEqual(len(report.errors), 1)
            self.assertEqual(report.errors[0]["stage"], "handoff")
            self.assertIn("DEGRADED", report.errors[0]["error"])
            self.assertIn("## Следующий шаг", report.errors[0]["error"])
            # Existing valid handoff must remain completely untouched
            self.assertEqual(handoff_path.read_text(encoding="utf-8"), original_handoff)
            # Archive must not have been written
            self.assertEqual(list((scope / "archive/handoffs").iterdir()), [])
            # Session must remain unarchived
            conn = sqlite3.connect(str(codex_db))
            try:
                (archived,) = conn.execute("SELECT archived FROM threads WHERE id = 't-trunc'").fetchone()
            finally:
                conn.close()
            self.assertEqual(archived, 0)

            # Direct validation checks: unclosed backtick, unclosed fence, empty final section
            unclosed_backtick = original_handoff + "\n- строка с `незакрытым кодом\n"
            self.assertTrue(any("бэктик" in p for p in validate_handoff_completeness(unclosed_backtick)))
            unclosed_fence = original_handoff + "\n```bash\necho broken\n"
            self.assertTrue(any("блок кода" in p for p in validate_handoff_completeness(unclosed_fence)))
            empty_tail = original_handoff.replace("- Продолжить работу\n", "")
            self.assertTrue(any("обрыв" in p or "пустая" in p for p in validate_handoff_completeness(empty_tail)))

            # make_rig_generator must fail and preserve handoff when finish_reason=='length' persists after retry
            class _FakeResp:
                def __init__(self, body: dict) -> None:
                    self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    self.status = 200

                def read(self) -> bytes:
                    return self._raw

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            seen_max_tokens: list[int] = []

            def always_length_opener(req, timeout):
                payload = json.loads(req.data.decode("utf-8"))
                seen_max_tokens.append(payload["max_tokens"])
                return _FakeResp({
                    "choices": [{
                        "finish_reason": "length",
                        "message": {"content": original_handoff},
                    }]
                })

            rig_gen = make_rig_generator(
                home=home,
                rig_url="http://127.0.0.1:8080/v1",
                rig_model="local",
                opener=always_length_opener,
            )
            report_len = run_auto_handoff(
                idle_minutes=30,
                apply=True,
                adapters=[adapter],
                generator=rig_gen,
                home=home,
                now=now,
            )
            self.assertEqual(len(seen_max_tokens), 2)
            self.assertGreater(seen_max_tokens[1], seen_max_tokens[0])
            self.assertEqual(report_len.handed_off, 0)
            self.assertEqual(len(report_len.errors), 1)
            self.assertIn("length_truncated", report_len.errors[0]["error"])
            self.assertEqual(handoff_path.read_text(encoding="utf-8"), original_handoff)

    def test_digest_budget_and_counts(self):
        from handoff_auto.core import load_auto_config
        from handoff_auto.models import digest_stats
        from handoff_auto.core import read_state

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _, _, demo = _write_oneam_env(home, max_bytes=12000)
            path = home / ".config/oneam/config.json"
            config = json.loads(path.read_text())
            for value in (None, False, -1, "123", 0, 320):
                config["digest_max_chars"] = value
                path.write_text(json.dumps(config))
                cfg = load_auto_config(home=home)
                self.assertEqual(cfg.digest_max_chars, 320 if value == 320 else 10000)
                self.assertEqual(cfg.max_bytes, 12000)

            source = home / "session.jsonl"
            texts = ["старый вопрос", "старый ответ", "ещё вопрос", "ответ", "тема", "А" * 2007]
            source.write_text("\n".join(json.dumps({
                "type": "event_msg",
                "payload": {"type": "agent_message" if i % 2 else "user_message", "message": text},
            }) for i, text in enumerate(texts)), encoding="utf-8")
            adapter = CodexAdapter(home=home)
            adapter.is_available = lambda: True
            adapter.list_idle_sessions = lambda *a, **kw: [
                IdleSession("codex", str(i), str(demo), 100 + i, source_path=str(source))
                for i in range(2)
            ]
            seen = []

            def generate(slug, old, digest, limit, latest):
                seen.append(digest)
                return "## Дата/ветка\n- main\n## Состояние сейчас\n- тест\n## Принятые решения\n- нет\n" \
                       "## В работе\n- тест\n## Ограничения/нельзя\n- нет\n## Следующий шаг\n- тест"

            report = run_auto_handoff(home=home, adapters=[adapter], generator=generate,
                                      apply=True, no_archive=True, now=1800000000)
            self.assertEqual(report.errors, [])
            self.assertLessEqual(len(seen[0]), 320)
            self.assertIn("тема", seen[0])
            self.assertEqual(report.projects[0].to_dict()["digest"], {
                "dropped_messages": 2, "shortened_messages": 1, "skipped_sessions": 1,
            })
            self.assertIsNone(digest_stats.get())
            self.assertEqual(read_state(cfg.state_file), {"codex:1": 101})

    def test_recent_topic_reaches_session_start(self):
        from unittest.mock import patch
        from handoff import resolve_session_context
        from handoff_auto.core import load_auto_config, resolve_handoff_target, write_project_handoff
        from handoff_auto.models import build_bounded_digest

        from handoff_auto.core import combine_session_digests
        start, end = "Макет А", "Макет Б. Статусы неизвестны."
        answer = start + "я" * (2007 - len(start + end)) + end
        self.assertEqual(len(answer), 2007)
        turns = [("user", "Что готово?"), ("assistant", "Проверяем."),
                 ("user", "Какие ещё проекты?"), ("assistant", answer)]
        digest = build_bounded_digest([("assistant", "х" * 20000)] + turns)
        for _, body in turns:
            self.assertIn(body, digest)
        short = build_bounded_digest(turns, max_chars=250)
        for part in ("Какие ещё проекты?", "Макет А", "…", "Статусы неизвестны."):
            self.assertIn(part, short)
        self.assertLessEqual(len(short), 250)

        topic = "Какие ещё проекты? Макет А и Макет Б. Статусы неизвестны. Выбора пока нет."
        for limit in (8000, 12000):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                _, _, demo = _write_oneam_env(home, max_bytes=limit)
                cfg = load_auto_config(home=home)
                target = resolve_handoff_target(cfg, "demo")
                old = "п" * 3700 + " --token sample_private_value"
                target.path.write_text(old, encoding="utf-8")
                generated = (
                    "# Handoff: demo\n## Дата/ветка\n- main\n"
                    "## Последняя тема разговора\n" + topic.replace(". ", ".\n") +
                    "\n## Состояние сейчас\n" + "- старые данные\n" * 500 +
                    "- хвост --token sample_private_value\n## Принятые решения\n- нет\n"
                    "## В работе\n- поиск\n## Ограничения/нельзя\n- нет\n## Следующий шаг\n- выбрать"
                )
                source = home / "session.jsonl"
                source.write_text("\n".join(json.dumps({
                    "type": "event_msg",
                    "payload": {"type": kind + "_message", "message": body},
                }) for kind, body in [("user" if r == "user" else "agent", t) for r, t in turns]),
                    encoding="utf-8")
                session = IdleSession("codex", "demo", str(demo), 123456, source_path=str(source))
                merged = combine_session_digests([(CodexAdapter(home=home), session)])
                gen = make_rig_generator(home=home, rig_url="http://localhost", rig_model="local")
                with patch("handoff_auto.core.ask_rig") as ask:
                    ask.return_value.content = generated
                    generated = gen("demo", old, merged, limit, None)
                    self.assertIn(answer, ask.call_args.args[0])
                    self.assertIn("Последняя тема разговора", ask.call_args.kwargs["system_prompt"])
                    ask.return_value.content = generated.replace("## Последняя тема разговора", "## Итог")
                    with self.assertRaises(IncompleteHandoffError):
                        gen("demo", old, merged, limit, None)
                with self.assertLogs("handoff_auto.core", level="INFO") as logs:
                    size = write_project_handoff(target, generated, max_bytes=cfg.max_bytes)
                self.assertNotIn("Макет", str(logs.output))
                self.assertEqual(size, target.path.stat().st_size)
                self.assertLessEqual(size, limit)
                with patch("pathlib.Path.home", return_value=home), \
                     patch("handoff.resolve_github_issues", return_value=None), \
                     patch("handoff.resolve_bridge_inbox", return_value=None), \
                     patch("handoff.resolve_kanban_inbox", return_value=None):
                    context, notice, _ = resolve_session_context(demo)
                self.assertIsNone(notice)
                self.assertIn(topic, context.replace("\n", " "))
                archives = [p.read_text(encoding="utf-8") for p in target.archive_dir.glob("*.md")]
                self.assertEqual(len(archives), 2)
                self.assertIn("хвост", "".join(archives))
                self.assertNotIn("sample_private_value", "".join(archives) + context)

    def test_fit_handoff_preserves_next_step_and_prompt_pruning(self) -> None:
        # Realistic oversized handoff where middle sections bloat past max_bytes
        bloated = (
            "# Handoff: demo\n\n"
            "## Дата/ветка\n- 2026-12-15, main\n\n"
            "## Состояние сейчас\n"
            + "\n".join(f"- Пункт состояния {i}: подробное описание с `code_{i}` и контекстом." for i in range(1, 25))
            + "\n\n## Принятые решения\n"
            + "\n".join(f"- Решение {i}: выбрали вариант А вместо Б из-за совместимости." for i in range(1, 15))
            + "\n\n## В работе\n- Задача в процессе\n\n"
            "## Ограничения/нельзя\n- Не затирать рабочий handoff\n\n"
            "## Следующий шаг\n"
            "- 1. Запустить тесты на Windows\n"
            "- 2. Собрать релиз v0.2.0\n"
        )
        self.assertGreater(len(bloated.encode("utf-8")), 1500)

        fitted = fit_handoff_to_budget(bloated, 1500)
        self.assertLessEqual(len((fitted + "\n").encode("utf-8")), 1500)
        self.assertEqual(validate_handoff_completeness(fitted), [])
        self.assertIn("## Следующий шаг", fitted)
        self.assertIn("- 1. Запустить тесты на Windows", fitted)
        self.assertIn("- 2. Собрать релиз v0.2.0", fitted)
        self.assertIn("archive/handoffs/", fitted)

        # Impossible byte limit must fail-closed with IncompleteHandoffError
        with self.assertRaises(IncompleteHandoffError):
            fit_handoff_to_budget(bloated, 80)

        # System prompt in make_rig_generator must instruct pruning and archive/log references
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_oneam_env(home)
            captured_prompts: list[str] = []

            class _FakeResp:
                def __init__(self, content: str) -> None:
                    self._raw = json.dumps({
                        "choices": [{"finish_reason": "stop", "message": {"content": content}}]
                    }, ensure_ascii=False).encode("utf-8")
                    self.status = 200

                def read(self) -> bytes:
                    return self._raw

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            def capture_opener(req, timeout):
                payload = json.loads(req.data.decode("utf-8"))
                captured_prompts.append(payload["messages"][0]["content"])
                return _FakeResp("## Последняя тема разговора\n- Итог\n" + fitted)

            gen = make_rig_generator(
                home=home,
                rig_url="http://127.0.0.1:8080/v1",
                rig_model="local",
                opener=capture_opener,
            )
            gen("demo", "старый handoff", "дайджест", 8000, None)
            self.assertEqual(len(captured_prompts), 1)
            self.assertIn("Вытесняй устаревшие", captured_prompts[0])
            self.assertIn("archive/handoffs/", captured_prompts[0])
            self.assertIn("log/demo.md", captured_prompts[0])
            self.assertIn("Следующий шаг", captured_prompts[0])

    def test_backtick_validation_allows_windows_trailing_backslash_paths(self) -> None:
        from handoff_auto.core import _safe_truncate_line_utf8

        handoff_with_win_paths = (
            "# Handoff: win-demo\n\n"
            "## Дата/ветка\n- 2026-12-15, main\n\n"
            "## Состояние сейчас\n"
            "- Репозиторий в `C:\\OneAM\\oneam\\` и архив в `D:\\vault\\archive\\`\n"
            "- Экранированный вне кода \\`символ и двойной ``code with ` inside``\n"
            "- Слэш перед кодом \\\\`C:\\temp\\`\n\n"
            "## Принятые решения\n- Ок\n\n"
            "## В работе\n- Ок\n\n"
            "## Ограничения/нельзя\n- Ок\n\n"
            "## Следующий шаг\n- Проверить `C:\\OneAM\\oneam\\`\n"
        )
        self.assertEqual(validate_handoff_completeness(handoff_with_win_paths), [])

        # Truly unclosed backtick with Windows path must still be flagged
        broken = handoff_with_win_paths + "- Обрыв `C:\\OneAM\\oneam\\\n"
        self.assertTrue(any("бэктик" in p for p in validate_handoff_completeness(broken)))

        # Truncating a line with a trailing-backslash code span must not corrupt it or falsely strip it
        line = "- Путь `C:\\OneAM\\` и длинный хвост текста для обрезки"
        truncated = _safe_truncate_line_utf8(line, 40)
        self.assertIn("`C:\\OneAM\\`", truncated)
        self.assertEqual(
            validate_handoff_completeness(
                handoff_with_win_paths.replace("- Ок\n", f"{truncated}\n", 1)
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()
