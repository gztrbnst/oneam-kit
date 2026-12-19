from contextlib import closing
from pathlib import Path
import hashlib
import sqlite3
import tempfile
import unittest

from bridge.rehearsal import fingerprint, rehearse, snapshot
from bridge.store import SessionBridge


class RehearsalTests(unittest.TestCase):
    def test_committed_wal_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "origin.sqlite"
            output = root / "private"
            owner = SessionBridge(db)
            owner.enqueue(sender="sender", recipient="worker", message="original payload")
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("UPDATE messages SET summary='committed in WAL'")
                conn.commit()
                expected = fingerprint(conn)
                conn.execute("UPDATE messages SET summary='uncommitted'")
                report = rehearse(db, output, 3)
                conn.rollback()
                self.assertEqual(fingerprint(conn), expected)
            self.assertTrue(report["ok"])
            self.assertEqual(report["backup_sha256"], hashlib.sha256((output / "backup.sqlite").read_bytes()).hexdigest())
            self.assertEqual(report["rows"]["messages"], 1)
            self.assertEqual(report["lock_probe"], "busy_then_released")
            self.assertNotIn("original payload", str(report))
            self.assertEqual({p.name for p in output.iterdir()}, {"backup.sqlite", "report.json"})
            with closing(sqlite3.connect(output / "backup.sqlite")) as backup:
                self.assertEqual(fingerprint(backup), expected)
            with self.assertRaises(FileExistsError):
                rehearse(db, output, 3)

    def test_no_overwrite_or_missing_source_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "absent.sqlite"
            with self.assertRaises(sqlite3.Error):
                snapshot(db, Path(tmp) / "backup.sqlite")
            self.assertFalse(db.exists())
            SessionBridge(db).register_session("sender")
            with self.assertRaises(FileExistsError):
                snapshot(db, db)
