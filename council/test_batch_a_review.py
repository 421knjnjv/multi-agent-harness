#!/usr/bin/env python3
"""Regression tests for the Batch A review blockers and F13 reason codes."""
import json
import tempfile
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import test_council as tc

CHECK = tc.check


def err_reason(r):
    try:
        return json.loads(r.stderr).get("reason_code")
    except Exception:
        return None


def failing_round(root, ver, vote="request_changes"):
    meta = tc.create_proposal(root, ver=ver, proposal_text=f"# P {ver}\n")
    tc.open_vote(root, ver=ver)
    tc.ballot(root, meta, "gpt", vote)
    tc.ballot(root, meta, "dsh", "agree")
    tc.ballot(root, meta, "claude", "agree")
    return tc.run(root, "tally", "p", ver, "--finalize")


def test_b1_record_tamper_cannot_flip_decision():
    with tempfile.TemporaryDirectory(prefix="fix-b1a-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.ballot(root, meta, "gpt", "request_changes")
        tc.ballot(root, meta, "dsh", "agree")
        tc.ballot(root, meta, "claude", "agree")
        bp = root / "ballots" / "p" / "v1" / "round-1" / "gpt.json"
        b = json.loads(bp.read_text(encoding="utf-8"))
        b["vote"] = "agree"
        bp.write_text(json.dumps(b), encoding="utf-8")
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2, "tampered ballot cannot pass finalize")
        CHECK(tc.state(root).get("phase") == "question", "tampered ballot finalize does not freeze")
        data = json.loads(r.stdout)
        CHECK(any(x.get("seat") == "gpt" and "changed after acceptance" in x.get("reason", "") for x in data["invalid"]),
              "tampered ballot reported as changed")
        CHECK(data.get("reason_code") == "INVALID_RECORD", "tally result has structured reason_code")
    with tempfile.TemporaryDirectory(prefix="fix-b1b-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        r = tc.run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "must-fix")
        bid = json.loads(r.stdout)["blocker_id"]
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta, seat, "agree")
        (root / "records" / "p" / "v1" / "blockers" / f"{bid}.json").unlink()
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2, "deleted blocker cannot pass finalize")
        CHECK(tc.state(root).get("phase") == "question", "deleted blocker finalize does not freeze")
        data = json.loads(r.stdout)
        CHECK(any(x.get("blocker_id") == bid and "missing" in x.get("reason", "") for x in data["invalid"]),
              "missing event-referenced blocker reported")
    with tempfile.TemporaryDirectory(prefix="fix-b1c-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        r = tc.run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "must-fix")
        bid = json.loads(r.stdout)["blocker_id"]
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta, seat, "agree")
        bp = root / "records" / "p" / "v1" / "blockers" / f"{bid}.json"
        row = json.loads(bp.read_text(encoding="utf-8"))
        row["condition"] = "changed"
        bp.write_text(json.dumps(row), encoding="utf-8")
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2, "changed blocker cannot pass finalize")
        data = json.loads(r.stdout)
        CHECK(any(x.get("blocker_id") == bid and "changed after acceptance" in x.get("reason", "") for x in data["invalid"]),
              "changed blocker reported")


def test_b2_revisions_preserve_failed_rounds_and_blockers():
    with tempfile.TemporaryDirectory(prefix="fix-b2-rev-") as td:
        root = Path(td)
        for ver in ("v1", "v2", "v3"):
            r = failing_round(root, ver)
            CHECK(r.returncode == 2, f"{ver} failed finalize")
            st = tc.state(root)
            CHECK(st.get("failed_rounds") == int(ver[1:]), f"{ver} cumulative failed_rounds")
        CHECK(tc.state(root).get("phase") == "escalated", "three failed rounds across revisions escalate")
        CHECK(tc.state(root).get("failed_rounds") == 3, "failed_rounds reaches 3")
    with tempfile.TemporaryDirectory(prefix="fix-b2-blocker-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        r = tc.run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "old-blocker")
        bid = json.loads(r.stdout)["blocker_id"]
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta, seat, "agree")
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2 and "open_blockers" in json.loads(r.stdout), "v1 blocked by open blocker")
        meta2 = tc.create_proposal(root, ver="v2", proposal_text="# v2\n")
        tc.open_vote(root, ver="v2")
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta2, seat, "agree")
        r = tc.run(root, "tally", "p", "v2", "--finalize")
        CHECK(r.returncode == 2, "prior version open blocker blocks v2 finalize")
        data = json.loads(r.stdout)
        CHECK(any(x.get("blocker_id") == bid and x.get("version") == "v1" for x in data["open_blockers"]),
              "prior blocker reported with version")
        CHECK(tc.state(root).get("phase") != "frozen", "v2 not frozen while prior blocker open")


def test_b3_b4_schema1_and_fake_idle():
    with tempfile.TemporaryDirectory(prefix="fix-b3-") as td:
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
        before = (root / "state.json").read_text(encoding="utf-8")
        manifest = tc.make_manifest(root, {"inputs/a.txt": "A\n"})
        prop = root / "p-v1.md"
        prop.write_text("# New\n", encoding="utf-8")
        r = tc.run(root, "register", "p", "v1", str(prop), "--title", "new",
                   "--manifest", str(manifest), "--manifest-root", str(root))
        CHECK(r.returncode == 3 and err_reason(r) == "INVALID_RECORD_SCHEMA", "schema 1 register refused")
        CHECK((root / "state.json").read_text(encoding="utf-8") == before, "schema 1 state unchanged")
    with tempfile.TemporaryDirectory(prefix="fix-b4-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        (root / "state.json").write_text(json.dumps({
            "schema": 2, "phase": "idle", "active_proposal": None, "active_version": None,
            "round": 0, "failed_rounds": 0, "last_tally": None, "last_tally_attempt": None,
            "changes_requested": False,
        }), encoding="utf-8")
        r = tc.run(root, "status")
        CHECK(r.returncode == 4, "fake idle with records rejected")


def test_b5_revision_during_distribute_rejected():
    with tempfile.TemporaryDirectory(prefix="fix-b5-") as td:
        root = Path(td)
        tc.create_proposal(root, ver="v1", proposal_text="# v1\n")
        prop = root / "p-v2.md"
        prop.write_text("# v2\n", encoding="utf-8")
        manifest = tc.make_manifest(root, {"inputs/a.txt": "A\n"})
        r = tc.run(root, "register", "p", "v2", str(prop), "--title", "v2",
                   "--manifest", str(manifest), "--manifest-root", str(root))
        CHECK(r.returncode == 3 and err_reason(r) == "ACTIVE_PROPOSAL_CONFLICT", "v2 during distribute rejected")
        CHECK(tc.state(root).get("active_version") == "v1", "active v1 preserved")


def test_b6_reason_codes():
    with tempfile.TemporaryDirectory(prefix="fix-b6-") as td:
        root = Path(td)
        r = tc.run(root, "register", "../bad", "v1", "/tmp/nope", "--title", "t",
                   "--manifest", "/tmp/nope", "--manifest-root", str(root))
        CHECK(r.returncode == 3 and err_reason(r) == "INVALID_IDENTIFIER", "invalid identifier reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        ev = root / "evidence" / "gpt.md"
        ev.parent.mkdir(parents=True, exist_ok=True)
        ev.write_text("x\n", encoding="utf-8")
        r = tc.run(root, "ballot", "p", "v1", "gpt", "agree", "--round", "1",
                   "--proposal-sha256", "0" * 64, "--baseline-sha256", meta["manifest_sha256"],
                   "--evidence", str(ev))
        CHECK(r.returncode == 4 and err_reason(r) == "PROPOSAL_DIGEST_MISMATCH", "proposal digest reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        ev = root / "evidence" / "gpt.md"
        ev.parent.mkdir(parents=True, exist_ok=True)
        ev.write_text("x\n", encoding="utf-8")
        r = tc.run(root, "ballot", "p", "v1", "gpt", "agree", "--round", "1",
                   "--proposal-sha256", meta["proposal_sha256"], "--baseline-sha256", "0" * 64,
                   "--evidence", str(ev))
        CHECK(r.returncode == 4 and err_reason(r) == "BASELINE_DIGEST_MISMATCH", "baseline digest reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        (root / "inputs" / "a.txt").write_text("changed\n", encoding="utf-8")
        r = tc.ballot(root, meta, "gpt", "agree")
        CHECK(r.returncode == 4 and err_reason(r) == "BASELINE_INPUT_CHANGED", "baseline input changed reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        (root / "inputs" / "a.txt").unlink()
        r = tc.ballot(root, meta, "gpt", "agree")
        CHECK(r.returncode == 4 and err_reason(r) == "BASELINE_INPUT_MISSING", "baseline input missing reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        r = tc.ballot(root, meta, "gpt", "agree", round_no=2)
        CHECK(r.returncode == 3 and err_reason(r) == "WRONG_ROUND", "wrong round reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.ballot(root, meta, "gpt", "agree")
        r = tc.ballot(root, meta, "gpt", "agree")
        CHECK(r.returncode == 3 and err_reason(r) == "DUPLICATE_BALLOT", "duplicate ballot reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        tc.open_vote(root, deadline=past)
        r = tc.ballot(root, meta, "gpt", "agree")
        CHECK(r.returncode == 3 and err_reason(r) == "DEADLINE_EXCEEDED", "deadline exceeded reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        prop = root / "q-v1.md"
        prop.write_text("# Q\n", encoding="utf-8")
        manifest = tc.make_manifest(root, {"inputs/a.txt": "A\n"})
        r = tc.run(root, "register", "q", "v1", str(prop), "--title", "q",
                   "--manifest", str(manifest), "--manifest-root", str(root))
        CHECK(r.returncode == 3 and err_reason(r) == "ACTIVE_PROPOSAL_CONFLICT", "active conflict reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        ev = root / "evidence" / "missing.md"
        r = tc.run(root, "ballot", "p", "v1", "gpt", "agree", "--round", "1",
                   "--proposal-sha256", meta["proposal_sha256"],
                   "--baseline-sha256", meta["manifest_sha256"], "--evidence", str(ev))
        CHECK(r.returncode == 6 and err_reason(r) == "EVIDENCE_MISMATCH", "evidence missing reason")


def test_b1_delete_revote_and_reopen_blocked():
    with tempfile.TemporaryDirectory(prefix="fix-b1-revote-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.ballot(root, meta, "gpt", "request_changes")
        tc.ballot(root, meta, "dsh", "agree")
        tc.ballot(root, meta, "claude", "agree")
        (root / "ballots" / "p" / "v1" / "round-1" / "gpt.json").unlink()
        r = tc.ballot(root, meta, "gpt", "agree")
        CHECK(r.returncode == 3 and err_reason(r) == "DUPLICATE_BALLOT", "deleted accepted ballot cannot be re-voted")
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2 and tc.state(root).get("phase") == "question", "deleted ballot cannot flip finalize")
        r = tc.run(root, "open-vote", "p", "v1", "--deadline",
                   (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        CHECK(r.returncode == 3, "deleted request_changes ballot still requires revision")
    with tempfile.TemporaryDirectory(prefix="fix-b1-reopen-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.ballot(root, meta, "gpt", "request_changes")
        tc.ballot(root, meta, "dsh", "agree")
        tc.ballot(root, meta, "claude", "agree")
        bp = root / "ballots" / "p" / "v1" / "round-1" / "gpt.json"
        b = json.loads(bp.read_text(encoding="utf-8"))
        b["vote"] = "agree"
        bp.write_text(json.dumps(b), encoding="utf-8")
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2, "tampered ballot finalize fails")
        CHECK(tc.state(root).get("changes_requested") is True, "event vote keeps changes_requested true")
        r = tc.run(root, "open-vote", "p", "v1", "--deadline",
                   (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        CHECK(r.returncode == 3, "tampered ballot cannot bypass revision requirement")


def test_b2_prior_blocker_status_and_old_version_resolution():
    with tempfile.TemporaryDirectory(prefix="fix-b2-resolve-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        r = tc.run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "old-blocker")
        bid = json.loads(r.stdout)["blocker_id"]
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta, seat, "agree")
        tc.run(root, "tally", "p", "v1", "--finalize")
        meta2 = tc.create_proposal(root, ver="v2", proposal_text="# v2\n")
        tc.open_vote(root, ver="v2")
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta2, seat, "agree")
        r = tc.run(root, "tally", "p", "v2", "--finalize")
        CHECK(r.returncode == 2, "v2 blocked by v1 blocker")
        r = tc.run(root, "status")
        CHECK(r.returncode == 0, "status remains readable after cross-version blocker tally")
        evidence = root / "evidence" / "resolve-old.md"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text("resolved old blocker\n", encoding="utf-8")
        r = tc.run(root, "blocker", "resolve", "p", "v1", bid, "--resolved-by", "dsh", "--evidence", str(evidence))
        CHECK(r.returncode == 0, "old version blocker can be resolved")
        r = tc.run(root, "status")
        CHECK(r.returncode == 0, "status after old blocker resolution ok")
        r = tc.run(root, "open-vote", "p", "v2", "--deadline",
                   (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        CHECK(r.returncode == 0, "v2 round 2 can open after blocker resolution")
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta2, seat, "agree", round_no=2)
        r = tc.run(root, "tally", "p", "v2", "--finalize")
        CHECK(r.returncode == 0 and tc.state(root).get("phase") == "frozen", "v2 passes after old blocker resolved")


def test_b4_empty_identifiers_rejected():
    with tempfile.TemporaryDirectory(prefix="fix-b4-empty-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        (root / "state.json").write_text(json.dumps({
            "schema": 2, "phase": "distribute", "active_proposal": "", "active_version": "",
            "manifest_sha256": "", "round": 0, "failed_rounds": 0,
        }), encoding="utf-8")
        r = tc.run(root, "status")
        CHECK(r.returncode == 4, "empty active identifiers rejected")


def test_b6_more_reason_codes():
    with tempfile.TemporaryDirectory(prefix="fix-b6-seat-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        ev = root / "evidence" / "x.md"
        ev.parent.mkdir(parents=True, exist_ok=True)
        ev.write_text("x\n", encoding="utf-8")
        r = tc.run(root, "ballot", "p", "v1", "badseat", "agree", "--round", "1",
                   "--proposal-sha256", meta["proposal_sha256"],
                   "--baseline-sha256", meta["manifest_sha256"], "--evidence", str(ev))
        CHECK(r.returncode == 3 and err_reason(r) == "INVALID_IDENTIFIER", "invalid seat has structured reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-voting-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        prop = root / "p-v2.md"
        prop.write_text("# v2\n", encoding="utf-8")
        manifest = tc.make_manifest(root, {"inputs/a.txt": "A\n"})
        r = tc.run(root, "register", "p", "v2", str(prop), "--title", "v2",
                   "--manifest", str(manifest), "--manifest-root", str(root))
        CHECK(r.returncode == 3 and err_reason(r) == "ACTIVE_PROPOSAL_CONFLICT", "voting register has structured reason")
    with tempfile.TemporaryDirectory(prefix="fix-b6-drift-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        pp = root / "proposals" / "p" / "v1.md"
        pp.write_text(pp.read_text(encoding="utf-8") + "\nchanged\n", encoding="utf-8")
        r = tc.ballot(root, meta, "gpt", "agree")
        CHECK(r.returncode == 4 and err_reason(r) == "PROPOSAL_DIGEST_MISMATCH", "proposal drift has structured reason")


def test_migration_with_existing_ballot():
    import shutil
    with tempfile.TemporaryDirectory(prefix="fix-migrate-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.ballot(root, meta, "gpt", "agree")
        shutil.rmtree(root / "records" / "p" / "v1" / "events")
        st = tc.state(root)
        for key in ("last_event_seq", "last_event_id", "last_event_sha256"):
            st.pop(key, None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "migrate", "--apply", "--authorize", "fix-test")
        CHECK(r.returncode == 0, "legacy schema2 migration with existing ballot")
        tc.ballot(root, meta, "dsh", "agree")
        tc.ballot(root, meta, "claude", "agree")
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 0 and tc.state(root).get("phase") == "frozen", "existing ballot still counts after migration")


def test_old_event_state_missing_failed_rounds():
    with tempfile.TemporaryDirectory(prefix="fix-old-event-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        st = tc.state(root)
        st.pop("failed_rounds", None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "status")
        CHECK(r.returncode == 0, "old event-backed state without failed_rounds remains readable")


def test_round3_migration_snapshot_and_old_state_compat():
    import shutil
    with tempfile.TemporaryDirectory(prefix="fix-r3-migrate-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.ballot(root, meta, "gpt", "request_changes")
        tc.ballot(root, meta, "dsh", "agree")
        tc.ballot(root, meta, "claude", "agree")
        shutil.rmtree(root / "records" / "p" / "v1" / "events")
        st = tc.state(root)
        for key in ("last_event_seq", "last_event_id", "last_event_sha256"):
            st.pop(key, None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "migrate", "--apply", "--authorize", "r3-migrate")
        CHECK(r.returncode == 0, "migration with request_changes ballot")
        (root / "ballots" / "p" / "v1" / "round-1" / "gpt.json").unlink()
        r = tc.ballot(root, meta, "gpt", "agree")
        CHECK(r.returncode == 3 and err_reason(r) == "DUPLICATE_BALLOT",
              "snapshot-registered ballot cannot be deleted and re-voted")
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2 and tc.state(root).get("phase") == "question", "deleted snapshot ballot cannot pass")
        CHECK(tc.state(root).get("changes_requested") is True, "snapshot request_changes still requires revision")
        r = tc.run(root, "open-vote", "p", "v1", "--deadline",
                   (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        CHECK(r.returncode == 3, "snapshot request_changes cannot be bypassed by re-vote")
    with tempfile.TemporaryDirectory(prefix="fix-r3-old-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        st = tc.state(root)
        st.pop("failed_rounds", None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "status")
        CHECK(r.returncode == 0, "old state status readable")
        r = tc.run(root, "verify", "p", "v1")
        CHECK(r.returncode == 0, "old state verify readable")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0 and json.loads(r.stdout).get("action") == "none", "old state recover sees consistency")
        r = tc.run(root, "migrate", "--dry-run")
        CHECK(r.returncode == 0 and json.loads(r.stdout).get("action") == "none", "old state migrate sees consistency")
    with tempfile.TemporaryDirectory(prefix="fix-r3-argparse-") as td:
        root = Path(td)
        r = tc.run(root, "ballot", "p", "v1", "gpt", "agree", "--round", "not-int",
                   "--proposal-sha256", "0" * 64, "--baseline-sha256", "0" * 64, "--evidence", "x")
        CHECK(r.returncode == 3 and err_reason(r) == "INVALID_REQUEST", "argparse errors are structured")


def _strip_failed_rounds_events(root, pid="p", ver="v1"):
    d = root / "records" / pid / ver / "events"
    prev = None
    for path in sorted(d.glob("event-*.json")):
        ev = json.loads(path.read_text(encoding="utf-8"))
        payload = ev.get("payload") or {}
        if ev.get("type") == "register":
            payload.pop("failed_rounds", None)
        elif ev.get("type") == "tally":
            payload.pop("failed_rounds_after", None)
        ev["prev_sha256"] = prev
        body = {k: v for k, v in ev.items() if k != "digest"}
        ev["digest"] = hashlib.sha256(
            json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        path.write_text(json.dumps(ev, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        prev = ev["digest"]


def test_round4_auto_bootstrap_and_history():
    import shutil
    with tempfile.TemporaryDirectory(prefix="fix-r4-bootstrap-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.ballot(root, meta, "gpt", "request_changes")
        shutil.rmtree(root / "records" / "p" / "v1" / "events")
        st = tc.state(root)
        for key in ("last_event_seq", "last_event_id", "last_event_sha256", "failed_rounds"):
            st.pop(key, None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.ballot(root, meta, "dsh", "agree")
        CHECK(r.returncode == 0, "auto bootstrap ballot accepted")
        snap = None
        for path in sorted((root / "records" / "p" / "v1" / "events").glob("event-*.json")):
            ev = json.loads(path.read_text(encoding="utf-8"))
            if ev.get("type") == "snapshot":
                snap = ev
        CHECK(snap is not None, "auto bootstrap snapshot created")
        CHECK(any(isinstance(x, dict) and x.get("seat") == "gpt" and x.get("vote") == "request_changes"
                  for x in (snap.get("payload") or {}).get("ballots") or []),
              "auto bootstrap snapshot stores ballot vote")
        (root / "ballots" / "p" / "v1" / "round-1" / "gpt.json").unlink()
        r = tc.ballot(root, meta, "gpt", "agree")
        CHECK(r.returncode == 3 and err_reason(r) == "DUPLICATE_BALLOT",
              "auto-bootstrap snapshot ballot cannot be re-voted")
        tc.ballot(root, meta, "claude", "agree")
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2, "deleted auto-bootstrap ballot fails finalize")
        CHECK(tc.state(root).get("changes_requested") is True, "auto-bootstrap request_changes is preserved")
    with tempfile.TemporaryDirectory(prefix="fix-r4-history-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        r = tc.run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "old")
        bid = json.loads(r.stdout)["blocker_id"]
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta, seat, "agree")
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2, "v1 blocked")
        meta2 = tc.create_proposal(root, ver="v2", proposal_text="# v2\n")
        tc.open_vote(root, ver="v2")
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta2, seat, "agree")
        shutil.rmtree(root / "records" / "p" / "v1")
        r = tc.run(root, "tally", "p", "v2", "--finalize")
        CHECK(r.returncode == 2, "missing prior-version records block v2")
        data = json.loads(r.stdout)
        CHECK(any(x.get("type") == "history" and x.get("version") == "v1" for x in data.get("invalid", [])),
              "missing history version reported")
        CHECK(tc.state(root).get("phase") != "frozen", "v2 not frozen with missing history records")


def test_round4_old_event_failed_rounds_recovery():
    with tempfile.TemporaryDirectory(prefix="fix-r4-oldfail-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2, "round1 missing fails")
        tc.open_vote(root)
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2, "round2 missing fails")
        _strip_failed_rounds_events(root)
        st = tc.state(root)
        st.pop("failed_rounds", None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        (root / "state.json").unlink()
        r = tc.run(root, "recover", "--apply", "--authorize", "r4-recover")
        CHECK(r.returncode == 0, "recover old events with two failures")
        CHECK(tc.state(root).get("failed_rounds") == 2, "recovered failed_rounds is 2, not zero")
        meta2 = tc.create_proposal(root, ver="v2", proposal_text="# v2\n")
        tc.open_vote(root, ver="v2")
        r = tc.run(root, "tally", "p", "v2", "--finalize")
        CHECK(r.returncode == 2 and tc.state(root).get("phase") == "escalated",
              "third cumulative failure escalates after old-event recovery")
    with tempfile.TemporaryDirectory(prefix="fix-r4-oldesc-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        for _ in range(3):
            tc.run(root, "tally", "p", "v1", "--finalize")
            if _ < 2:
                tc.open_vote(root)
        CHECK(tc.state(root).get("phase") == "escalated", "round3 escalated")
        _strip_failed_rounds_events(root)
        st = tc.state(root)
        st.pop("failed_rounds", None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        (root / "state.json").unlink()
        r = tc.run(root, "recover", "--apply", "--authorize", "r4-recover-escalated")
        CHECK(r.returncode == 0, "recover old escalated state")
        CHECK(tc.state(root).get("phase") == "escalated" and tc.state(root).get("failed_rounds") == 3,
              "old escalated state recovers with 3 failures")
        r = tc.run(root, "status")
        CHECK(r.returncode == 0, "old escalated state status ok after recovery")


def test_round5_history_seal_versions_and_stale_state():
    import shutil
    with tempfile.TemporaryDirectory(prefix="fix-r5-version-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.ballot(root, meta, "gpt", "request_changes")
        tc.ballot(root, meta, "dsh", "agree")
        tc.ballot(root, meta, "claude", "agree")
        tc.run(root, "tally", "p", "v1", "--finalize")
        meta2 = tc.create_proposal(root, ver="v2", proposal_text="# v2\n")
        prop = root / "p-v1b.md"
        prop.write_text("# v1\n", encoding="utf-8")
        manifest = tc.make_manifest(root, {"inputs/a.txt": "A\n"})
        r = tc.run(root, "register", "p", "v01", str(prop), "--title", "v01",
                   "--manifest", str(manifest), "--manifest-root", str(root))
        CHECK(r.returncode == 3 and err_reason(r) == "INVALID_IDENTIFIER", "v01 rejected")
        # Remove v1 metadata/records; registering v1 again must not jump behind active v2.
        for pth in (root / "proposals" / "p" / "v1.md", root / "proposals" / "p" / "v1.json",
                    root / "proposals" / "p" / "v1.manifest"):
            if pth.exists():
                pth.unlink()
        if (root / "records" / "p" / "v1").exists():
            shutil.rmtree(root / "records" / "p" / "v1")
        r = tc.run(root, "register", "p", "v1", str(prop), "--title", "v1",
                   "--manifest", str(manifest), "--manifest-root", str(root))
        CHECK(r.returncode == 3 and err_reason(r) == "ACTIVE_PROPOSAL_CONFLICT",
              "cannot register a lower version after v2")
        CHECK(tc.state(root).get("active_version") == "v2", "active v2 preserved")
    with tempfile.TemporaryDirectory(prefix="fix-r5-seal-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        r = tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(r.returncode == 2, "v1 fails to question")
        r = tc.run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "last-event")
        bid = json.loads(r.stdout)["blocker_id"]
        meta2 = tc.create_proposal(root, ver="v2", proposal_text="# v2\n")
        ev1 = sorted((root / "records" / "p" / "v1" / "events").glob("event-*.json"))
        ev1[-1].unlink()
        (root / "records" / "p" / "v1" / "blockers" / f"{bid}.json").unlink()
        tc.open_vote(root, ver="v2")
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta2, seat, "agree")
        r = tc.run(root, "tally", "p", "v2", "--finalize")
        CHECK(r.returncode == 2, "truncated prior event chain blocks v2")
        data = json.loads(r.stdout)
        CHECK(any(x.get("type") == "history" and x.get("version") == "v1" and "seal" in x.get("reason", "")
                  for x in data.get("invalid", [])), "history seal mismatch reported")
        prop3 = root / "p-v3.md"
        prop3.write_text("# v3\n", encoding="utf-8")
        manifest3 = tc.make_manifest(root, {"inputs/a.txt": "A\n"})
        r = tc.run(root, "register", "p", "v3", str(prop3), "--title", "v3",
                   "--manifest", str(manifest3), "--manifest-root", str(root))
        CHECK(r.returncode == 4, "cannot reseal truncated history with v3")
    with tempfile.TemporaryDirectory(prefix="fix-r5-rollback-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.run(root, "tally", "p", "v1", "--finalize")
        old_state = (root / "state.json").read_text(encoding="utf-8")
        meta2 = tc.create_proposal(root, ver="v2", proposal_text="# v2\n")
        tc.open_vote(root, ver="v2")
        (root / "state.json").write_text(old_state, encoding="utf-8")
        r = tc.run(root, "status")
        CHECK(r.returncode == 4, "rolled-back old active state rejected")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0 and json.loads(r.stdout).get("action") == "rewrite_state",
              "recover detects superseded state and plans rewrite")
        r = tc.run(root, "recover", "--apply", "--authorize", "r5-rollback")
        CHECK(r.returncode == 0, "recover restores latest version")
        CHECK(tc.state(root).get("active_version") == "v2" and tc.state(root).get("phase") == "voting",
              "state points at latest v2 voting")


def test_round5_prior_snapshot_failed_rounds():
    import shutil
    with tempfile.TemporaryDirectory(prefix="fix-r5-snapshot-fail-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.run(root, "tally", "p", "v1", "--finalize")
        tc.open_vote(root)
        tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(tc.state(root).get("failed_rounds") == 2, "v1 has two failures")
        shutil.rmtree(root / "records" / "p" / "v1" / "events")
        st = tc.state(root)
        for key in ("last_event_seq", "last_event_id", "last_event_sha256"):
            st.pop(key, None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "migrate", "--apply", "--authorize", "r5-snapshot")
        CHECK(r.returncode == 0, "v1 migrated to snapshot with failures")
        meta2 = tc.create_proposal(root, ver="v2", proposal_text="# v2\n")
        _strip_failed_rounds_events(root, ver="v2")
        (root / "state.json").unlink()
        r = tc.run(root, "recover", "--apply", "--authorize", "r5-recover")
        CHECK(r.returncode == 0, "recover v2 using v1 snapshot failure count")
        CHECK(tc.state(root).get("failed_rounds") == 2, "snapshot-persisted failures counted")
        tc.open_vote(root, ver="v2")
        r = tc.run(root, "tally", "p", "v2", "--finalize")
        CHECK(r.returncode == 2 and tc.state(root).get("phase") == "escalated",
              "third cumulative failure escalates from snapshot-persisted history")


def test_round6_legacy_state_failures_and_noncanonical_version():
    import shutil
    with tempfile.TemporaryDirectory(prefix="fix-r6-legacy-fail-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        tc.run(root, "tally", "p", "v1", "--finalize")
        tc.open_vote(root)
        tc.run(root, "tally", "p", "v1", "--finalize")
        CHECK(tc.state(root).get("failed_rounds") == 2, "v1 two failures")
        meta2 = tc.create_proposal(root, ver="v2", proposal_text="# v2\n")
        tc.open_vote(root, ver="v2")
        shutil.rmtree(root / "records" / "p" / "v2" / "events")
        st = tc.state(root)
        for key in ("last_event_seq", "last_event_id", "last_event_sha256", "failed_rounds"):
            st.pop(key, None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "tally", "p", "v2", "--finalize")
        CHECK(r.returncode == 2 and tc.state(root).get("phase") == "escalated",
              "legacy v2 no-event state counts prior v1 failures before auto bootstrap")
        CHECK(tc.state(root).get("failed_rounds") == 3, "effective failed rounds reaches 3")
    with tempfile.TemporaryDirectory(prefix="fix-r6-noncanonical-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        (root / "records" / "p" / "v01").mkdir(parents=True)
        r = tc.run(root, "status")
        CHECK(r.returncode == 4 and err_reason(r) == "INVALID_RECORD_SCHEMA",
              "existing noncanonical historical version fails closed")


def test_round6_cross_proposal_rollback():
    with tempfile.TemporaryDirectory(prefix="fix-r6-cross-") as td:
        root = Path(td)
        meta_a = tc.create_proposal(root, pid="a", ver="v1", proposal_text="# A\n")
        tc.open_vote(root, pid="a")
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta_a, seat, "agree")
        r = tc.run(root, "tally", "a", "v1", "--finalize")
        CHECK(r.returncode == 0, "A frozen")
        old_state = (root / "state.json").read_text(encoding="utf-8")
        meta_b = tc.create_proposal(root, pid="b", ver="v1", proposal_text="# B\n")
        tc.open_vote(root, pid="b")
        (root / "state.json").write_text(old_state, encoding="utf-8")
        r = tc.run(root, "status")
        CHECK(r.returncode == 4, "rolled-back cross-proposal state rejected")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0 and json.loads(r.stdout).get("action") == "rewrite_state",
              "recover detects other open proposal")
        r = tc.run(root, "recover", "--apply", "--authorize", "r6-cross")
        CHECK(r.returncode == 0, "recover restores other open proposal")
        CHECK(tc.state(root).get("active_proposal") == "b" and tc.state(root).get("phase") == "voting",
              "state restored to B voting")


def _legacy_v2_state_after_v1_failures(root):
    import shutil
    meta = tc.create_proposal(root, pid="p", ver="v1")
    tc.open_vote(root, pid="p", ver="v1")
    tc.run(root, "tally", "p", "v1", "--finalize")
    tc.open_vote(root, pid="p", ver="v1")
    tc.run(root, "tally", "p", "v1", "--finalize")
    meta2 = tc.create_proposal(root, pid="p", ver="v2", proposal_text="# v2\n")
    tc.open_vote(root, pid="p", ver="v2")
    shutil.rmtree(root / "records" / "p" / "v2" / "events")
    st = tc.state(root)
    for key in ("last_event_seq", "last_event_id", "last_event_sha256", "failed_rounds"):
        st.pop(key, None)
    (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
    return meta, meta2


def test_round7_legacy_paths_and_history_switch():
    import shutil
    with tempfile.TemporaryDirectory(prefix="fix-r7-preview-") as td:
        root = Path(td)
        meta, meta2 = _legacy_v2_state_after_v1_failures(root)
        r = tc.run(root, "tally", "p", "v2", "--preview")
        CHECK(r.returncode == 2, "preview on legacy no-event state")
        CHECK(tc.state(root).get("failed_rounds") == 2, "preview fills effective failed_rounds")
        r = tc.run(root, "status")
        CHECK(r.returncode == 0, "status readable after preview auto bootstrap")
        r = tc.ballot(root, meta2, "gpt", "agree")
        CHECK(r.returncode == 0, "ballot on legacy no-event state")
        CHECK(tc.state(root).get("failed_rounds") == 2, "ballot keeps effective failed_rounds")
        r = tc.run(root, "status")
        CHECK(r.returncode == 0, "status readable after ballot auto bootstrap")
    with tempfile.TemporaryDirectory(prefix="fix-r7-migrate-") as td:
        root = Path(td)
        meta, meta2 = _legacy_v2_state_after_v1_failures(root)
        r = tc.run(root, "migrate", "--apply", "--authorize", "r7-migrate")
        CHECK(r.returncode == 0, "migrate legacy no-event state with prior failures")
        CHECK(tc.state(root).get("failed_rounds") == 2, "migrate fills effective failed_rounds")
        r = tc.run(root, "status")
        CHECK(r.returncode == 0, "status readable after migration with failures")
    with tempfile.TemporaryDirectory(prefix="fix-r7-noncanonical-noevent-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        shutil.rmtree(root / "records" / "p" / "v1" / "events")
        st = tc.state(root)
        for key in ("last_event_seq", "last_event_id", "last_event_sha256", "failed_rounds"):
            st.pop(key, None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        (root / "records" / "p" / "v01").mkdir(parents=True)
        r = tc.run(root, "status")
        CHECK(r.returncode == 4 and err_reason(r) == "INVALID_RECORD_SCHEMA",
              "no-event state still rejects existing noncanonical version")
    with tempfile.TemporaryDirectory(prefix="fix-r7-switch-") as td:
        root = Path(td)
        meta_a = tc.create_proposal(root, pid="a", ver="v1", proposal_text="# A\n")
        tc.open_vote(root, pid="a")
        tc.run(root, "tally", "a", "v1", "--finalize")
        meta_a2 = tc.create_proposal(root, pid="a", ver="v2", proposal_text="# A2\n")
        tc.open_vote(root, pid="a", ver="v2")
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta_a2, seat, "agree")
        tc.run(root, "tally", "a", "v2", "--finalize")
        meta_b = tc.create_proposal(root, pid="b", ver="v1", proposal_text="# B\n")
        tc.open_vote(root, pid="b")
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta_b, seat, "agree")
        tc.run(root, "tally", "b", "v1", "--finalize")
        evs = sorted((root / "records" / "a" / "v1" / "events").glob("event-*.json"))
        evs[-1].unlink()
        prop = root / "a-v3.md"
        prop.write_text("# A3\n", encoding="utf-8")
        manifest = tc.make_manifest(root, {"inputs/a.txt": "A\n"})
        r = tc.run(root, "register", "a", "v3", str(prop), "--title", "A3",
                   "--manifest", str(manifest), "--manifest-root", str(root))
        CHECK(r.returncode == 4, "switching proposals cannot reseal old proposal history")
        CHECK(tc.state(root).get("active_proposal") == "b", "active B preserved")


def test_round7_two_open_proposals_ambiguous():
    import shutil
    with tempfile.TemporaryDirectory(prefix="fix-r7-ambiguous-") as td:
        root = Path(td)
        meta_a = tc.create_proposal(root, pid="a", ver="v1", proposal_text="# A\n")
        tc.open_vote(root, pid="a")
        a_state = (root / "state.json").read_text(encoding="utf-8")
        saved_events = root / ".a-events-voting"
        shutil.copytree(root / "records" / "a" / "v1" / "events", saved_events)
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta_a, seat, "agree")
        tc.run(root, "tally", "a", "v1", "--finalize")
        meta_b = tc.create_proposal(root, pid="b", ver="v1", proposal_text="# B\n")
        tc.open_vote(root, pid="b")
        shutil.rmtree(root / "records" / "a" / "v1" / "events")
        shutil.copytree(saved_events, root / "records" / "a" / "v1" / "events")
        (root / "state.json").write_text(a_state, encoding="utf-8")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(json.loads(r.stdout).get("action") == "ambiguous", "two open proposals are ambiguous")
        CHECK(r.returncode == 4, "ambiguous recovery exits 4")


def test_round8_migrate_precheck_and_failed_rounds():
    import shutil
    with tempfile.TemporaryDirectory(prefix="fix-r8-migrate-precheck-") as td:
        root = Path(td)
        meta = tc.create_proposal(root)
        tc.open_vote(root)
        shutil.rmtree(root / "records" / "p" / "v1" / "events")
        st = tc.state(root)
        for key in ("last_event_seq", "last_event_id", "last_event_sha256", "failed_rounds"):
            st.pop(key, None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        (root / "records" / "p" / "v01").mkdir(parents=True)
        before = (root / "state.json").read_text(encoding="utf-8")
        r = tc.run(root, "migrate", "--apply", "--authorize", "r8-precheck")
        CHECK(r.returncode == 4, "migrate apply prechecks noncanonical version")
        CHECK((root / "state.json").read_text(encoding="utf-8") == before, "migrate failure leaves state unchanged")
        CHECK(not list((root / "records" / "p" / "v1" / "events").glob("event-*.json")) if
              (root / "records" / "p" / "v1" / "events").exists() else True,
              "migrate failure writes no events")
    with tempfile.TemporaryDirectory(prefix="fix-r8-failed-count-") as td:
        root = Path(td)
        meta, meta2 = _legacy_v2_state_after_v1_failures(root)
        st = tc.state(root)
        st["failed_rounds"] = 0
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "status")
        CHECK(r.returncode == 4, "wrong explicit failed_rounds on no-event state rejected")
        st["failed_rounds"] = 2
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "status")
        CHECK(r.returncode == 0, "matching explicit failed_rounds accepted")
        r = tc.run(root, "tally", "p", "v2", "--finalize")
        CHECK(r.returncode == 2 and tc.state(root).get("phase") == "escalated",
              "matching explicit failed_rounds still escalates on third failure")
    with tempfile.TemporaryDirectory(prefix="fix-r8-legacy-frozen-") as td:
        root = Path(td)
        meta = tc.create_proposal(root, pid="a", ver="v1", proposal_text="# A\n")
        tc.open_vote(root, pid="a")
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta, seat, "agree")
        tc.run(root, "tally", "a", "v1", "--finalize")
        shutil.rmtree(root / "records" / "a" / "v1" / "events")
        st = tc.state(root)
        for key in ("last_event_seq", "last_event_id", "last_event_sha256", "failed_rounds"):
            st.pop(key, None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        prop = root / "b-v1.md"
        prop.write_text("# B\n", encoding="utf-8")
        manifest = tc.make_manifest(root, {"inputs/a.txt": "A\n"})
        r = tc.run(root, "register", "b", "v1", str(prop), "--title", "B",
                   "--manifest", str(manifest), "--manifest-root", str(root))
        CHECK(r.returncode == 3 and err_reason(r) == "MIGRATION_REQUIRED",
              "legacy frozen active proposal must be migrated before switching")
        CHECK(tc.state(root).get("active_proposal") == "a", "active A preserved")
    with tempfile.TemporaryDirectory(prefix="fix-r8-escalated-rollback-") as td:
        root = Path(td)
        meta_a = tc.create_proposal(root, pid="a", ver="v1", proposal_text="# A\n")
        tc.open_vote(root, pid="a")
        for seat in ("gpt", "dsh", "claude"):
            tc.ballot(root, meta_a, seat, "agree")
        tc.run(root, "tally", "a", "v1", "--finalize")
        old_state = (root / "state.json").read_text(encoding="utf-8")
        meta_b = tc.create_proposal(root, pid="b", ver="v1", proposal_text="# B\n")
        tc.open_vote(root, pid="b")
        for rnd in (1, 2, 3):
            tc.run(root, "tally", "b", "v1", "--finalize")
            if rnd < 3:
                tc.open_vote(root, pid="b")
        CHECK(tc.state(root).get("phase") == "escalated", "B escalated")
        (root / "state.json").write_text(old_state, encoding="utf-8")
        r = tc.run(root, "status")
        CHECK(r.returncode == 4, "rolled-back state with escalated open proposal rejected")
        r = tc.run(root, "recover", "--dry-run")
        CHECK(r.returncode == 0 and json.loads(r.stdout).get("action") == "rewrite_state",
              "recover detects escalated open proposal")


def test_round8_snapshot_inherits_all_seals():
    import shutil
    with tempfile.TemporaryDirectory(prefix="fix-r8-snapshot-seal-") as td:
        root = Path(td)
        meta = tc.create_proposal(root, pid="p", ver="v1")
        tc.open_vote(root)
        tc.run(root, "tally", "p", "v1", "--finalize")
        r = tc.run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "old")
        bid = json.loads(r.stdout)["blocker_id"]
        meta2 = tc.create_proposal(root, pid="p", ver="v2", proposal_text="# v2\n")
        tc.open_vote(root, ver="v2")
        tc.run(root, "tally", "p", "v2", "--finalize")
        meta3 = tc.create_proposal(root, pid="p", ver="v3", proposal_text="# v3\n")
        shutil.rmtree(root / "records" / "p" / "v3" / "events")
        st = tc.state(root)
        for key in ("last_event_seq", "last_event_id", "last_event_sha256", "failed_rounds"):
            st.pop(key, None)
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = tc.run(root, "migrate", "--apply", "--authorize", "r8-snapshot")
        CHECK(r.returncode == 0, "v3 migrated to snapshot")
        ev1 = sorted((root / "records" / "p" / "v1" / "events").glob("event-*.json"))
        ev1[-1].unlink()
        (root / "records" / "p" / "v1" / "blockers" / f"{bid}.json").unlink()
        tc.open_vote(root, ver="v3")
        r = tc.run(root, "tally", "p", "v3", "--finalize")
        CHECK(r.returncode == 2, "snapshot v3 still checks earlier v2 seal")
        data = json.loads(r.stdout)
        CHECK(any(x.get("type") == "history" and x.get("version") == "v1" and "seal" in x.get("reason", "")
                  for x in data.get("invalid", [])), "earlier v2 seal catches v1 truncation from snapshot")


def main():
    test_b1_record_tamper_cannot_flip_decision()
    test_b2_revisions_preserve_failed_rounds_and_blockers()
    test_b3_b4_schema1_and_fake_idle()
    test_b5_revision_during_distribute_rejected()
    test_b6_reason_codes()
    test_b1_delete_revote_and_reopen_blocked()
    test_b2_prior_blocker_status_and_old_version_resolution()
    test_b4_empty_identifiers_rejected()
    test_b6_more_reason_codes()
    test_migration_with_existing_ballot()
    test_old_event_state_missing_failed_rounds()
    test_round3_migration_snapshot_and_old_state_compat()
    test_round4_auto_bootstrap_and_history()
    test_round4_old_event_failed_rounds_recovery()
    test_round5_history_seal_versions_and_stale_state()
    test_round5_prior_snapshot_failed_rounds()
    test_round6_legacy_state_failures_and_noncanonical_version()
    test_round6_cross_proposal_rollback()
    test_round7_legacy_paths_and_history_switch()
    test_round7_two_open_proposals_ambiguous()
    test_round8_migrate_precheck_and_failed_rounds()
    test_round8_snapshot_inherits_all_seals()
    print("ALL BATCH A REVIEW-FIX TESTS PASSED")


if __name__ == "__main__":
    main()
