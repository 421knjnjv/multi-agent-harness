#!/usr/bin/env python3
"""Batch D regression tests: event history, deterministic replay, recovery,
schema migration/compatibility, and rollback drills. Runs only in temporary roots."""
import json
import shutil
import tempfile
from pathlib import Path

import test_council as tc

CHECK = tc.check


def events(root, pid="p", ver="v1"):
    d = Path(root) / "records" / pid / ver / "events"
    return sorted(d.glob("event-*.json")) if d.exists() else []


def load_ev(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def passed_voting_flow(root, finalize=True):
    meta = tc.create_proposal(root)
    tc.open_vote(root)
    for seat in ("gpt", "dsh", "claude"):
        r = tc.ballot(root, meta, seat, "agree")
        CHECK(r.returncode == 0, f"ballot {seat}")
    if finalize:
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 0, "finalize passes")
    return meta


def test_event_history_and_status_json():
    with tempfile.TemporaryDirectory(prefix="council-d-events-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        evs = events(root)
        CHECK(len(evs) == 1, "register creates first event")
        CHECK(load_ev(evs[0])["type"] == "register", "first event is register")
        tc.open_vote(root)
        evs = events(root)
        CHECK(len(evs) == 2 and load_ev(evs[1])["type"] == "open-vote", "open-vote event appended")
        for seat in ("gpt", "dsh", "claude"):
            r = tc.ballot(root, meta, seat, "agree")
            CHECK(r.returncode == 0, f"ballot {seat}")
        evs = events(root)
        CHECK(len(evs) == 5, "ballot events appended")
        CHECK(all(load_ev(e)["prev_sha256"] is not None for e in evs[1:]), "event chain linked")
        r = tc.run(root, "status", "--json")
        CHECK(r.returncode == 0, "status --json ok")
        data = json.loads(r.stdout)
        CHECK(data.get("schema") == 1 and data.get("tool") == "council-status", "status document versioned")
        CHECK(data["compatibility"]["event_history"] is True, "status reports event history")
        CHECK(data["compatibility"]["reconstructable"] is True, "status reports reconstructable")
        CHECK(data["events"]["count"] == 5, "status event count")
        r = tc.run(root, "verify", "p", "v1")
        CHECK(r.returncode == 0, "verify event-backed proposal ok")
        CHECK(json.loads(r.stdout).get("event_history_ok") is True, "verify reports event history")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0, "recover dry-run ok")
        data = json.loads(r.stdout)
        CHECK(data["action"] == "none" and data["recoverable"] is True, "consistent state needs no recovery")


def test_recover_missing_corrupt_and_mismatch():
    with tempfile.TemporaryDirectory(prefix="council-d-missing-state-") as td:
        root = Path(td)
        passed_voting_flow(root)
        before_events = len(events(root))
        (root / "state.json").unlink()
        r = tc.run(root, "status")
        CHECK(r.returncode == 4, "missing state rejected by status")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0, "dry-run missing state ok")
        data = json.loads(r.stdout)
        CHECK(data["action"] == "rewrite_state" and data["current_state"] == "missing", "missing state recoverable")
        r = tc.run(root, "recover", "--apply")
        CHECK(r.returncode == 3, "apply without authorization rejected")
        CHECK(not (root / "state.json").exists(), "unauthorized apply did not write state")
        r = tc.run(root, "recover", "--apply", "--authorize", "test-drill")
        CHECK(r.returncode == 0, "authorized recover applied")
        data = json.loads(r.stdout)
        CHECK(data.get("applied") is True, "apply reports applied")
        CHECK(tc.state(root)["phase"] == "frozen", "recovered state is frozen")
        CHECK(len(events(root)) == before_events + 1, "recovery event appended")
        r = tc.run(root, "status", "--json")
        CHECK(r.returncode == 0, "status after recovery ok")
    with tempfile.TemporaryDirectory(prefix="council-d-corrupt-state-") as td:
        root = Path(td)
        passed_voting_flow(root)
        (root / "state.json").write_text("{broken", encoding="utf-8")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0, "dry-run corrupt state ok")
        data = json.loads(r.stdout)
        CHECK(data["action"] == "rewrite_state" and data["current_state"] == "corrupt", "corrupt state recoverable")
        r = tc.run(root, "recover", "--apply", "--authorize", "test-drill")
        CHECK(r.returncode == 0, "recover corrupt applied")
        data = json.loads(r.stdout)
        backup = root / data["backup"]
        CHECK(backup.is_file(), "pre-recovery state backup exists")
        CHECK(backup.read_text(encoding="utf-8") == "{broken", "backup preserves corrupt bytes")
        CHECK(tc.state(root)["phase"] == "frozen", "state restored after corrupt recovery")
    with tempfile.TemporaryDirectory(prefix="council-d-mismatch-state-") as td:
        root = Path(td)
        passed_voting_flow(root)
        st = tc.state(root)
        st["phase"] = "voting"
        st["last_tally"] = None
        st["last_tally_attempt"] = None
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "status")
        CHECK(r.returncode == 4, "tampered state rejected before recovery")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0, "dry-run mismatch ok")
        data = json.loads(r.stdout)
        CHECK(data["action"] == "rewrite_state" and data["current_state"] == "mismatch", "mismatch recoverable")
        r = tc.run(root, "recover", "--apply", "--authorize", "test-drill")
        CHECK(r.returncode == 0, "mismatch recover applied")
        CHECK(tc.state(root)["phase"] == "frozen", "mismatch recovered to event state")


def test_recover_rejects_unrecoverable():
    with tempfile.TemporaryDirectory(prefix="council-d-tamper-event-") as td:
        root = Path(td)
        passed_voting_flow(root)
        evp = events(root)[-1]
        ev = load_ev(evp)
        ev["payload"]["passed"] = False
        evp.write_text(json.dumps(ev), encoding="utf-8")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 4, "tampered event digest rejected")
        CHECK(json.loads(r.stdout)["action"] == "unrecoverable", "tampered event unrecoverable")
    with tempfile.TemporaryDirectory(prefix="council-d-missing-event-") as td:
        root = Path(td)
        passed_voting_flow(root)
        events(root)[-1].unlink()
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 4, "missing last event rejected")
        CHECK("event history ends" in json.dumps(json.loads(r.stdout)), "missing event reason reported")
    with tempfile.TemporaryDirectory(prefix="council-d-orphan-record-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        extra = root / "ballots" / "p" / "v1" / "round-2" / "gpt.json"
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_text("{}", encoding="utf-8")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 4, "orphan record rejected")
        CHECK(json.loads(r.stdout)["action"] == "unrecoverable", "orphan record unrecoverable")
    with tempfile.TemporaryDirectory(prefix="council-d-orphan-no-state-") as td:
        root = Path(td)
        (root / "proposals" / "p").mkdir(parents=True)
        (root / "proposals" / "p" / "v1.md").write_text("# orphan\n", encoding="utf-8")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 4, "orphan data without state/event history rejected")
    with tempfile.TemporaryDirectory(prefix="council-d-empty-") as td:
        root = Path(td)
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0, "empty root dry-run ok")
        data = json.loads(r.stdout)
        CHECK(data["action"] == "none" and data["current_state"] == "missing", "empty root needs no recovery")


def test_recover_backup_and_rollback_drill():
    with tempfile.TemporaryDirectory(prefix="council-d-rollback-") as td:
        root = Path(td)
        passed_voting_flow(root)
        st = tc.state(root)
        old_events = len(events(root))
        st["phase"] = "voting"
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "recover", "--apply", "--authorize", "rollback-drill")
        CHECK(r.returncode == 0, "recovery applied")
        data = json.loads(r.stdout)
        backup = root / data["backup"]
        CHECK(backup.is_file(), "rollback backup exists")
        CHECK(json.loads(backup.read_text(encoding="utf-8"))["phase"] == "voting", "backup holds pre-recovery state")
        # Rollback: restore the pre-recovery snapshot; events/records stay intact.
        shutil.copyfile(backup, root / "state.json")
        CHECK(tc.state(root)["phase"] == "voting", "state rolled back to backup")
        r = tc.run(root, "status")
        CHECK(r.returncode == 4, "rolled-back stale state detected")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0 and json.loads(r.stdout)["action"] == "rewrite_state", "rollback remains recoverable")
        r = tc.run(root, "recover", "--apply", "--authorize", "rollback-drill-2")
        CHECK(r.returncode == 0, "second recovery applied")
        CHECK(tc.state(root)["phase"] == "frozen", "state recovered again")
        CHECK(len(events(root)) == old_events + 2, "recovery events preserved alongside rollback")


def test_migrate_legacy_schema1_read_only():
    with tempfile.TemporaryDirectory(prefix="council-d-legacy1-") as td:
        root = Path(td)
        (root / "proposals" / "legacy").mkdir(parents=True)
        (root / "proposals" / "legacy" / "v1.md").write_text("# Legacy\n", encoding="utf-8")
        (root / "proposals" / "legacy" / "v1.json").write_text(json.dumps({
            "proposal_id": "legacy", "version": "v1", "title": "legacy", "baseline": "old",
            "sha256": "0" * 64, "file": "proposals/legacy/v1.md", "open_blockers": [],
        }), encoding="utf-8")
        (root / "state.json").write_text(json.dumps({
            "schema": 1, "phase": "frozen", "active_proposal": "legacy", "active_version": "v1",
            "baseline": "old", "last_tally": None,
        }), encoding="utf-8")
        state_before = (root / "state.json").read_text(encoding="utf-8")
        r = tc.run(root, "status", "--json")
        CHECK(r.returncode == 0, "legacy schema 1 status readable")
        data = json.loads(r.stdout)
        CHECK(data["compatibility"]["reader"] == "legacy-schema-1", "legacy reader identified")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0, "legacy recover dry-run ok")
        CHECK(json.loads(r.stdout)["action"] == "legacy-schema-1-read-only", "legacy recover read-only")
        r = tc.run(root, "migrate", "--dry-run")
        CHECK(r.returncode == 0, "legacy migrate dry-run ok")
        CHECK(json.loads(r.stdout)["action"] == "legacy-schema-1-read-only", "legacy migrate read-only")
        r = tc.run(root, "migrate", "--apply", "--authorize", "should-not-run")
        CHECK(r.returncode == 3, "legacy migration apply refused")
        CHECK((root / "state.json").read_text(encoding="utf-8") == state_before, "legacy state unchanged")


def test_migrate_schema2_snapshot():
    with tempfile.TemporaryDirectory(prefix="council-d-legacy2-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        # Simulate a schema-2 state created before Batch D: remove event history and pointers.
        shutil.rmtree(root / "records" / "p" / "v1" / "events")
        st = tc.state(root)
        for key in ("last_event_seq", "last_event_id", "last_event_sha256"):
            st.pop(key, None)
        st["updated_at"] = "2026-01-01T00:00:00+00:00"
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "status", "--json")
        CHECK(r.returncode == 0, "legacy schema 2 status readable")
        data = json.loads(r.stdout)
        CHECK(data["compatibility"]["reader"] == "legacy-schema-2", "legacy schema 2 reader identified")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0, "legacy schema 2 recover dry-run ok")
        CHECK(json.loads(r.stdout)["action"] == "migration_required", "legacy schema 2 needs migration")
        r = tc.run(root, "migrate", "--dry-run")
        CHECK(r.returncode == 0, "legacy schema 2 migrate dry-run ok")
        CHECK(json.loads(r.stdout)["action"] == "snapshot_needed", "migration snapshot planned")
        r = tc.run(root, "migrate", "--apply")
        CHECK(r.returncode == 3, "migration apply without authorization rejected")
        r = tc.run(root, "migrate", "--apply", "--authorize", "test-migrate")
        CHECK(r.returncode == 0, "migration applied")
        data = json.loads(r.stdout)
        CHECK(data.get("applied") is True, "migration reports applied")
        evs = events(root)
        CHECK(len(evs) == 1 and load_ev(evs[0])["type"] == "snapshot", "snapshot event created")
        CHECK("last_event_seq" in tc.state(root), "state now points at event history")
        r = tc.run(root, "status", "--json")
        CHECK(r.returncode == 0, "status after migration ok")
        CHECK(json.loads(r.stdout)["compatibility"]["event_history"] is True, "migrated state is event-backed")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0 and json.loads(r.stdout)["action"] == "none", "recover after migration sees consistency")
        # New events continue from the snapshot.
        r = tc.ballot(root, meta, "gpt", "agree")
        CHECK(r.returncode == 0, "ballot after migration accepted")
        CHECK(len(events(root)) == 2 and load_ev(events(root)[1])["type"] == "ballot", "new event sequence continues")
        r = tc.run(root, "verify", "p", "v1")
        CHECK(r.returncode == 0, "verify after migration ok")
        CHECK(json.loads(r.stdout).get("event_history_ok") is True, "verify reports migrated event history")


def test_event_audit_blocks_tampered_ballot_verify():
    with tempfile.TemporaryDirectory(prefix="council-d-audit-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.ballot(root, meta, "gpt", "agree")
        bp = root / "ballots" / "p" / "v1" / "round-1" / "gpt.json"
        bp.write_text(bp.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        r = tc.run(root, "verify", "p", "v1")
        CHECK(r.returncode == 4, "verify rejects tampered event-referenced ballot")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 4, "recover rejects tampered event-referenced ballot")


def main():
    test_event_history_and_status_json()
    test_recover_missing_corrupt_and_mismatch()
    test_recover_rejects_unrecoverable()
    test_recover_backup_and_rollback_drill()
    test_migrate_legacy_schema1_read_only()
    test_migrate_schema2_snapshot()
    test_event_audit_blocks_tampered_ballot_verify()
    print("ALL BATCH D TESTS PASSED")


if __name__ == "__main__":
    main()
