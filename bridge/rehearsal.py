"""Offline Bridge cutover rehearsal. The source is opened only for online backup."""

import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from threading import Thread
import time

from .http_transport import BridgeRemoteConfig, RemoteSessionBridge, serve_bridge
from .sqlite_storage import SCHEMA_VERSION
from .store import BridgeError, SessionBridge, wake_body


def require(condition, stage):
    if not condition:
        raise RuntimeError(stage)


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)


def fingerprint(conn):
    """Include SQL schema, all records, sequence counters and schema version."""
    require(conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "integrity")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    require(version == SCHEMA_VERSION, "schema version")
    digest = hashlib.sha256(str(version).encode())
    for line in conn.iterdump():
        digest.update(line.encode() + b"\n")
    return digest.digest()


def snapshot(source, target):
    """Pin one read transaction including committed WAL pages. Never overwrite."""
    with closing(readonly(source)) as src:
        src.execute("BEGIN")
        before = fingerprint(src)
        with target.open("xb"):
            pass
        target.chmod(0o600)
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
            # Keep each restored image self-contained, including after read-only opens.
            require(dst.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete", "journal mode")
            require(fingerprint(dst) == before, "backup mismatch")
    return before


@contextmanager
def isolated_server(path, recipient):
    policy = path.with_suffix(".json")
    token = secrets.token_hex(32)
    grants = {name: [recipient] for name in ("read", "deliver", "wake", "send")}
    policy.write_text(json.dumps({"test": {"token": token, "grants": grants}}), encoding="utf-8")
    server = serve_bridge(host="127.0.0.1", port=0, db_path=path, clients_file=policy)
    # Wait for request handlers as well as the accept loop before returning ownership.
    server.daemon_threads = False
    # serve_bridge creates a fresh handler class for this server only.
    server.RequestHandlerClass.timeout = 5.0
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        yield RemoteSessionBridge(BridgeRemoteConfig(url=url, token=token, timeout_sec=8))
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def measure(count, operation):
    samples = []
    errors = busy = 0
    for i in range(count):
        start = time.perf_counter_ns()
        try:
            operation(i)
        except (BridgeError, sqlite3.Error, OSError) as exc:
            errors += 1
            if getattr(exc, "sqlite_errorcode", 0) in (5, 6) or "locked" in str(exc):
                busy += 1
        else:
            samples.append((time.perf_counter_ns() - start) / 1e6)
    samples.sort()
    result = {"requests": count, "errors": errors, "visible_busy": busy}
    for percentile in (50, 95, 99):
        index = math.ceil(percentile * len(samples) / 100) - 1
        result[f"p{percentile}_ms"] = round(samples[index], 3) if samples else None
    return result


def benchmark(client, address, count):
    def send(i):
        client.enqueue(sender=address, recipient=address, message=f"sample-{i}")

    return {
        "enqueue": measure(count, send),
        "pending": measure(count, lambda _: client.status(recipient=address, pending_only=True)),
    }


def probe_lock(path):
    """Intentional collision on a disposable DB, outside the cutover window."""
    with closing(sqlite3.connect(path)) as holder, closing(sqlite3.connect(path, timeout=0)) as probe:
        holder.execute("BEGIN IMMEDIATE")
        try:
            probe.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != 5 and "locked" not in str(exc):
                raise
        else:
            raise RuntimeError("lock was not exclusive")
        holder.rollback()
        probe.execute("BEGIN IMMEDIATE")
        probe.rollback()


def rehearse(source, output, count):
    require(1 <= count <= 1000, "sample count")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    backup = output / "backup.sqlite"
    original = snapshot(source, backup)
    report = {"schema": SCHEMA_VERSION, "backup_sha256": hashlib.sha256(backup.read_bytes()).hexdigest()}
    with closing(readonly(backup)) as conn:
        report["rows"] = {name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                          for name in ("messages", "wakes", "sessions")}
    address = "test-" + secrets.token_hex(12)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        root = Path(temp)
        baseline, working = root / "baseline.sqlite", root / "working.sqlite"
        require(snapshot(backup, baseline) == original, "baseline restore")
        report["local"] = benchmark(SessionBridge(baseline), address, count)
        require(snapshot(backup, working) == original, "pre-cutover restore")
        with isolated_server(working, address) as remote:
            report["http"] = benchmark(remote, address, count)
            stop = remote.enqueue(sender=address, recipient=address, message="pause", kind="stop")
            token = remote.reserve_wake(address)
            require(token, "wake reservation")
            remote.finish_wake(address, token, transport="test")
            require(remote.active_stops(address)[0]["id"] == stop["id"], "remote STOP")
        # No local writer is opened until all HTTP handlers have stopped.
        recovered = root / "recovered.sqlite"
        snapshot(working, recovered)
        local = SessionBridge(recovered)
        require(local.active_stops(address)[0]["id"] == stop["id"], "rollback STOP")
        require(local.observe_wake(address, wake_body(token, address)), "rollback wake")
        local.cancel(address, stop["id"], "test rollback")
        require(not local.active_stops(address), "cancel STOP")
        with closing(readonly(recovered)) as conn:
            queued = conn.execute("SELECT COUNT(*) FROM messages WHERE recipient=? AND state='queued'",
                                  (address,)).fetchone()[0]
        require(queued == count - report["http"]["enqueue"]["errors"], "lost writes")
        probe_lock(baseline)
        require(snapshot(backup, root / "restored.sqlite") == original, "final restore")
    report.update(rollback="ok", lock_probe="busy_then_released")
    report["ok"] = all(not stat["errors"] for mode in ("local", "http") for stat in report[mode].values())
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="new private directory outside the repository")
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("keep backups outside the repository")
    os.environ["no_proxy"] = "127.0.0.1"
    os.umask(0o077)
    report = rehearse(args.source, args.output, args.samples)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
