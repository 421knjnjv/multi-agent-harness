#!/usr/bin/env python3
"""Batch A regression tests. Runs only in temporary COUNCIL_ROOT directories."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

CLERK = Path(__file__).with_name("council.py")
LAST = None


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run(root, *args):
    global LAST
    env = dict(os.environ, COUNCIL_ROOT=str(root))
    LAST = subprocess.run([sys.executable, str(CLERK), *args], capture_output=True, text=True, env=env, timeout=20)
    return LAST


def check(cond, label):
    if not cond:
        if LAST is not None:
            print("LAST rc=", LAST.returncode, "stdout=", LAST.stdout, "stderr=", LAST.stderr, file=sys.stderr)
        raise AssertionError(label)
    print("PASS", label)


def make_manifest(root, files):
    lines = []
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        lines.append(f"{sha(p)}  {rel}")
    mf = root / "manifest.sha256"
    mf.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return mf


def create_proposal(root, pid="p", ver="v1", proposal_text="# Proposal\n"):
    proposal = root / f"{pid}-{ver}.md"
    proposal.write_text(proposal_text, encoding="utf-8")
    manifest = make_manifest(root, {
        "inputs/a.txt": "A\n",
        "inputs/b.txt": "B\n",
    })
    r = run(root, "register", pid, ver, str(proposal), "--title", "test",
            "--manifest", str(manifest), "--manifest-root", str(root))
    check(r.returncode == 0, f"register {pid} {ver}")
    meta = json.loads((root / "proposals" / pid / f"{ver}.json").read_text(encoding="utf-8"))
    return meta


def open_vote(root, pid="p", ver="v1", deadline=None):
    deadline = deadline or (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    r = run(root, "open-vote", pid, ver, "--deadline", deadline)
    check(r.returncode == 0, "open-vote")
    return r


def ballot(root, meta, seat, vote, *, round_no=1, evidence=None, reason="ok"):
    if evidence is None:
        evidence = root / "evidence" / f"{seat}.md"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(f"{seat}:{vote}\n", encoding="utf-8")
    return run(root, "ballot", meta["proposal_id"], meta["version"], seat, vote,
               "--round", str(round_no),
               "--proposal-sha256", meta["proposal_sha256"],
               "--baseline-sha256", meta["manifest_sha256"],
               "--evidence", str(evidence), "--reason", reason)


def state(root):
    return json.loads((root / "state.json").read_text(encoding="utf-8"))


def test_happy_path():
    with tempfile.TemporaryDirectory(prefix="council-a-happy-") as td:
        root = Path(td)
        meta = create_proposal(root)
        r = ballot(root, meta, "gpt", "agree")
        check(r.returncode == 3, "ballot before open-vote rejected")
        open_vote(root)
        r = ballot(root, meta, "gpt", "agree")
        check(r.returncode == 0, "gpt ballot accepted")
        r = ballot(root, meta, "gpt", "agree")
        check(r.returncode == 3, "duplicate ballot rejected")
        r = ballot(root, meta, "dsh", "agree")
        check(r.returncode == 0, "dsh ballot accepted")
        r = ballot(root, meta, "claude", "agree_with_notes")
        check(r.returncode == 0, "claude ballot accepted")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 0, "preview passes")
        result = json.loads(r.stdout)
        check(result["passed"] is True and result["mode"] == "preview", "preview result")
        check(state(root)["phase"] == "voting", "preview does not freeze")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 0, "finalize passes")
        check(state(root)["phase"] == "frozen", "finalize freezes")
        tallies = sorted((root / "records" / "p" / "v1" / "tallies").glob("tally-*.json"))
        check([p.name for p in tallies] == ["tally-0001.json", "tally-0002.json"], "numbered tally attempts preserved")
        r = ballot(root, meta, "gpt", "agree")
        check(r.returncode == 3, "frozen state rejects ballot")
        r = run(root, "open-vote", "p", "v1", "--deadline", (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        check(r.returncode == 3, "frozen state rejects open-vote")
        r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "x")
        check(r.returncode == 3, "frozen state rejects blocker")


def test_missing_and_rounds():
    with tempfile.TemporaryDirectory(prefix="council-a-missing-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "preview with missing ballots fails")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "missing ballots do not pass")
        check(state(root)["phase"] == "question", "failed finalize moves to question")
        open_vote(root)
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "round 2 missing fails")
        open_vote(root)
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "round 3 missing fails")
        check(state(root)["phase"] == "escalated", "third failed round escalates")


def test_deadline_and_blockers():
    with tempfile.TemporaryDirectory(prefix="council-a-block-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "need proof")
        check(r.returncode == 0, "blocker add")
        blocker_id = json.loads(r.stdout)["blocker_id"]
        for seat, vote in [("gpt", "agree"), ("dsh", "agree"), ("claude", "agree_with_notes")]:
            r = ballot(root, meta, seat, vote)
            check(r.returncode == 0, f"ballot {seat}")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "open blocker blocks approval")
        check(json.loads(r.stdout)["open_blockers"], "open blocker reported")
        evidence = root / "evidence" / "blocker-resolution.md"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text("resolved\n", encoding="utf-8")
        r = run(root, "blocker", "resolve", "p", "v1", blocker_id, "--resolved-by", "dsh", "--evidence", str(evidence))
        check(r.returncode == 0, "blocker resolve")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 0, "resolved blocker allows approval")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 0, "finalize after resolution")


def test_blocker_resolution_after_failed_finalize():
    with tempfile.TemporaryDirectory(prefix="council-a-late-blocker-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "later")
        bid = json.loads(r.stdout)["blocker_id"]
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "open blocker fails finalize")
        ev = root / "evidence" / "late-res.md"; ev.parent.mkdir(parents=True, exist_ok=True); ev.write_text("resolved\n", encoding="utf-8")
        r = run(root, "blocker", "resolve", "p", "v1", bid, "--resolved-by", "dsh", "--evidence", str(ev))
        check(r.returncode == 0, "resolve after failed finalize")
        r = run(root, "open-vote", "p", "v1", "--deadline", (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        check(r.returncode == 0, "open next round after resolving blocker")
        r = run(root, "status")
        check(r.returncode == 0, "status allowed after blocker resolution in later round")
    with tempfile.TemporaryDirectory(prefix="council-a-blocker-lost-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "lost")
        bid = json.loads(r.stdout)["blocker_id"]
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        run(root, "tally", "p", "v1", "--finalize")
        (root / "records" / "p" / "v1" / "blockers" / f"{bid}.json").unlink()
        r = run(root, "status")
        check(r.returncode == 4, "missing recorded blocker rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-invalid-blocker-deleted-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "corrupt-res")
        bid = json.loads(r.stdout)["blocker_id"]
        ev = root / "evidence" / "res-invalid.md"; ev.parent.mkdir(parents=True, exist_ok=True); ev.write_text("resolved\n", encoding="utf-8")
        run(root, "blocker", "resolve", "p", "v1", bid, "--resolved-by", "dsh", "--evidence", str(ev))
        res_path = root / "records" / "p" / "v1" / "blockers" / f"{bid}.resolve.json"
        res = json.loads(res_path.read_text(encoding="utf-8")); res["proposal_id"] = "other"; res_path.write_text(json.dumps(res), encoding="utf-8")
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "corrupt blocker resolution fails finalize")
        (root / "records" / "p" / "v1" / "blockers" / f"{bid}.json").unlink()
        r = run(root, "status")
        check(r.returncode == 4, "missing blocker referenced by invalid tally rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-preview-blocker-deleted-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "preview-open")
        bid = json.loads(r.stdout)["blocker_id"]
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "preview records open blocker")
        (root / "records" / "p" / "v1" / "blockers" / f"{bid}.json").unlink()
        r = run(root, "status")
        check(r.returncode == 4, "blocker deleted after preview rejected")


def test_corrupt_resolution_after_freeze():
    with tempfile.TemporaryDirectory(prefix="council-a-corrupt-res-frozen-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "x")
        bid = json.loads(r.stdout)["blocker_id"]
        ev = root / "evidence" / "res-frozen.md"; ev.parent.mkdir(parents=True, exist_ok=True); ev.write_text("resolved\n", encoding="utf-8")
        run(root, "blocker", "resolve", "p", "v1", bid, "--resolved-by", "dsh", "--evidence", str(ev))
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 0, "finalize with resolved blocker passes")
        ev.write_text("tampered\n", encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "corrupt blocker resolution after freeze rejected")


def test_deadline():
    with tempfile.TemporaryDirectory(prefix="council-a-deadline-") as td:
        root = Path(td)
        meta = create_proposal(root)
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        open_vote(root, deadline=past)
        r = ballot(root, meta, "gpt", "agree")
        check(r.returncode == 3, "late ballot rejected")


def test_deadline_boundary_in_tally():
    with tempfile.TemporaryDirectory(prefix="council-a-boundary-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat in ("gpt", "dsh", "claude"):
            r = ballot(root, meta, seat, "agree")
            check(r.returncode == 0, f"ballot {seat}")
        st = state(root)
        bp = root / "ballots" / "p" / "v1" / "round-1" / "gpt.json"
        b = json.loads(bp.read_text(encoding="utf-8")); b["received_at"] = st["deadline_at"]; bp.write_text(json.dumps(b), encoding="utf-8")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "ballot exactly at deadline is late")
        data = json.loads(r.stdout)
        check(any(x.get("seat") == "gpt" for x in data["invalid"]), "boundary-late ballot reported")


def test_drift():
    with tempfile.TemporaryDirectory(prefix="council-a-drift-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        (root / "inputs" / "a.txt").write_text("A changed\n", encoding="utf-8")
        r = ballot(root, meta, "gpt", "agree")
        check(r.returncode == 4, "baseline drift rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-proposal-drift-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        with open(root / "proposals" / "p" / "v1.md", "a", encoding="utf-8") as f:
            f.write("\nchanged\n")
        r = ballot(root, meta, "gpt", "agree")
        check(r.returncode == 4, "proposal drift rejected")


def test_concurrency_and_bad_records():
    with tempfile.TemporaryDirectory(prefix="council-a-concurrent-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        ev = root / "evidence" / "gpt.md"
        ev.parent.mkdir(parents=True, exist_ok=True)
        ev.write_text("gpt\n", encoding="utf-8")
        args = [sys.executable, str(CLERK), "ballot", "p", "v1", "gpt", "agree",
                "--round", "1", "--proposal-sha256", meta["proposal_sha256"],
                "--baseline-sha256", meta["manifest_sha256"], "--evidence", str(ev)]
        env = dict(os.environ, COUNCIL_ROOT=str(root))
        p1 = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        p2 = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        out1, err1 = p1.communicate(timeout=20)
        out2, err2 = p2.communicate(timeout=20)
        codes = sorted([p1.returncode, p2.returncode])
        check(codes == [0, 3], f"concurrent duplicate yields one success and one rejection: {codes}")
        ballot_file = root / "ballots" / "p" / "v1" / "round-1" / "gpt.json"
        check(ballot_file.is_file(), "one ballot record preserved")
    with tempfile.TemporaryDirectory(prefix="council-a-badrecord-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        bad = root / "ballots" / "p" / "v1" / "round-1" / "gpt.json"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("[]\n", encoding="utf-8")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "malformed ballot does not pass")
        data = json.loads(r.stdout)
        check(any(x.get("seat") == "gpt" for x in data["invalid"]), "malformed ballot reported")


def test_path_validation():
    with tempfile.TemporaryDirectory(prefix="council-a-path-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = run(root, "ballot", "../x", "v1", "gpt", "agree", "--round", "1",
                "--proposal-sha256", meta["proposal_sha256"], "--baseline-sha256", meta["manifest_sha256"],
                "--evidence", str(root / "inputs" / "a.txt"))
        check(r.returncode == 3, "invalid proposal id rejected in ballot")
        r = run(root, "tally", "../x", "v1", "--preview")
        check(r.returncode == 3, "invalid proposal id rejected in tally")
    with tempfile.TemporaryDirectory(prefix="council-a-manifest-") as td:
        root = Path(td)
        proposal = root / "proposal.md"; proposal.write_text("# P\n", encoding="utf-8")
        mf = root / "manifest.sha256"; mf.write_text(f"{'0'*64}  ../outside\n", encoding="utf-8")
        r = run(root, "register", "p", "v1", str(proposal), "--title", "t", "--manifest", str(mf), "--manifest-root", str(root))
        check(r.returncode == 4, "manifest parent traversal rejected")


def test_negative_votes_and_corruption():
    with tempfile.TemporaryDirectory(prefix="council-a-negative-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat, vote in [("gpt", "request_changes"), ("dsh", "block"), ("claude", "abstain")]:
            r = ballot(root, meta, seat, vote)
            check(r.returncode == 0, f"negative vote {vote} accepted")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "negative votes do not pass")
        data = json.loads(r.stdout)
        check(data["votes"] == {"gpt": "request_changes", "dsh": "block", "claude": "abstain"}, "all vote types recorded")
        check(bool(data["open_blockers"]), "block vote creates linked blocker")
    with tempfile.TemporaryDirectory(prefix="council-a-corrupt-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        (root / "state.json").write_text("{broken", encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "corrupt state rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-incomplete-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        (root / "proposals" / "p" / "v1.json").unlink()
        r = run(root, "verify", "p", "v1")
        check(r.returncode == 4, "missing proposal metadata rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-missing-state-") as td:
        root = Path(td)
        meta = create_proposal(root)
        (root / "state.json").unlink()
        r = run(root, "status")
        check(r.returncode == 4, "missing state with existing records rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-oldver-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat in ("gpt", "dsh", "claude"):
            r = ballot(root, meta, seat, "agree")
            check(r.returncode == 0, f"ballot {seat}")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 0, "v1 finalizes")
        meta2 = create_proposal(root, ver="v2", proposal_text="# Proposal v2\n")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 3, "old version rejected after v2 registration")
        check(meta2["version"] == "v2", "v2 registered")


def test_revision_flow():
    with tempfile.TemporaryDirectory(prefix="council-a-revision-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat, vote in [("gpt", "request_changes"), ("dsh", "agree"), ("claude", "agree")]:
            r = ballot(root, meta, seat, vote)
            check(r.returncode == 0, f"ballot {seat}")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "request_changes blocks finalization")
        st = state(root)
        check(st["phase"] == "question" and st.get("changes_requested") is True, "changes_requested recorded")
        r = run(root, "open-vote", "p", "v1", "--deadline", (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        check(r.returncode == 3, "cannot reopen vote without revision")
        meta2 = create_proposal(root, ver="v2", proposal_text="# Proposal v2\n")
        check(state(root)["phase"] == "distribute", "revision resets phase")
        check(state(root).get("changes_requested") is False, "revision clears changes_requested")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 3, "old version rejected after revision")
        open_vote(root, ver="v2")
        check(state(root)["active_version"] == "v2" and meta2["version"] == "v2", "revised version is active")


def test_wrong_digests_and_metadata():
    with tempfile.TemporaryDirectory(prefix="council-a-digests-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        ev = root / "evidence" / "gpt.md"; ev.parent.mkdir(parents=True, exist_ok=True); ev.write_text("x\n", encoding="utf-8")
        r = run(root, "ballot", "p", "v1", "gpt", "agree", "--round", "1",
                "--proposal-sha256", "0" * 64, "--baseline-sha256", meta["manifest_sha256"],
                "--evidence", str(ev))
        check(r.returncode == 4, "wrong proposal digest rejected")
        r = run(root, "ballot", "p", "v1", "gpt", "agree", "--round", "1",
                "--proposal-sha256", meta["proposal_sha256"], "--baseline-sha256", "0" * 64,
                "--evidence", str(ev))
        check(r.returncode == 4, "wrong baseline digest rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-meta-mismatch-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        mp = root / "proposals" / "p" / "v1.json"
        m = json.loads(mp.read_text(encoding="utf-8")); m["proposal_id"] = "other"; mp.write_text(json.dumps(m), encoding="utf-8")
        r = run(root, "verify", "p", "v1")
        check(r.returncode == 4, "metadata identity mismatch rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-empty-state-") as td:
        root = Path(td)
        (root / "state.json").write_text("{}", encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "empty state object rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-meta-type-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        mp = root / "proposals" / "p" / "v1.json"
        m = json.loads(mp.read_text(encoding="utf-8")); m["manifest_file"] = 123; mp.write_text(json.dumps(m), encoding="utf-8")
        r = run(root, "verify", "p", "v1")
        check(r.returncode == 4, "wrong-typed metadata field rejected")
        r = run(root, "status")
        check(r.returncode == 4, "status rejects wrong-typed metadata")
    with tempfile.TemporaryDirectory(prefix="council-a-meta-schema-bool-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        mp = root / "proposals" / "p" / "v1.json"
        m = json.loads(mp.read_text(encoding="utf-8")); m["schema"] = True; mp.write_text(json.dumps(m), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "status rejects boolean proposal schema")


def test_interrupted_finalization_and_replay():
    with tempfile.TemporaryDirectory(prefix="council-a-interrupt-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat in ("gpt", "dsh", "claude"):
            r = ballot(root, meta, seat, "agree")
            check(r.returncode == 0, f"ballot {seat}")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 0, "finalize passes")
        st = state(root); st["phase"] = "voting"; (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "passing final tally with non-frozen state rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-round-replay-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = ballot(root, meta, "gpt", "agree")
        check(r.returncode == 0, "round 1 gpt ballot")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "round 1 incomplete")
        open_vote(root)
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "round 2 missing ballots")
        data = json.loads(r.stdout)
        check(set(data["missing"]) == {"gpt", "dsh", "claude"}, "round 1 ballot is not replayed in round 2")
    with tempfile.TemporaryDirectory(prefix="council-a-failed-interrupt-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = ballot(root, meta, "gpt", "agree")
        check(r.returncode == 0, "partial ballot")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "failed finalize")
        st = state(root); st["phase"] = "voting"; (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "failed finalize tally with voting state rejected")


def test_corrupt_blocker_resolution():
    with tempfile.TemporaryDirectory(prefix="council-a-blocker-bad-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        ids = []
        for _ in range(2):
            r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "x")
            check(r.returncode == 0, "blocker add")
            ids.append(json.loads(r.stdout)["blocker_id"])
        ev = root / "evidence" / "res.md"; ev.parent.mkdir(parents=True, exist_ok=True); ev.write_text("res\n", encoding="utf-8")
        r = run(root, "blocker", "resolve", "p", "v1", ids[0], "--resolved-by", "dsh", "--evidence", str(ev))
        check(r.returncode == 0, "resolve first blocker")
        src = root / "records" / "p" / "v1" / "blockers" / f"{ids[0]}.resolve.json"
        dst = src.with_name(f"{ids[1]}.resolve.json")
        dst.write_bytes(src.read_bytes())
        for seat in ("gpt", "dsh", "claude"):
            r = ballot(root, meta, seat, "agree")
            check(r.returncode == 0, f"ballot {seat}")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "copied blocker resolution rejected")
        data = json.loads(r.stdout)
        check(any(x.get("blocker_id") == ids[1] for x in data["invalid"]), "blocker resolution metadata mismatch reported")


def test_negative_votes_individual_and_dispatch_guard():
    for vote in ("request_changes", "block", "abstain"):
        with tempfile.TemporaryDirectory(prefix=f"council-a-neg-{vote}-") as td:
            root = Path(td)
            meta = create_proposal(root)
            open_vote(root)
            for seat, v in [("gpt", vote), ("dsh", "agree"), ("claude", "agree")]:
                r = ballot(root, meta, seat, v)
                check(r.returncode == 0, f"ballot {seat}")
            r = run(root, "tally", "p", "v1", "--preview")
            check(r.returncode == 2, f"{vote} prevents approval")
            data = json.loads(r.stdout)
            check(data["votes"].get("gpt") == vote, f"{vote} recorded")
    src = CLERK.read_text(encoding="utf-8")
    check("subprocess" not in src and "os.system" not in src and "Popen" not in src, "clerk has no dispatch path")


def test_concurrent_registration():
    with tempfile.TemporaryDirectory(prefix="council-a-concurrent-reg-") as td:
        root = Path(td)
        proposal = root / "proposal.md"
        proposal.write_text("# P\n", encoding="utf-8")
        manifest = make_manifest(root, {"inputs/a.txt": "A\n"})
        args = [sys.executable, str(CLERK), "register", "p", "v1", str(proposal),
                "--title", "t", "--manifest", str(manifest), "--manifest-root", str(root)]
        env = dict(os.environ, COUNCIL_ROOT=str(root))
        p1 = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        p2 = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        p1.communicate(timeout=20)
        p2.communicate(timeout=20)
        check(sorted([p1.returncode, p2.returncode]) == [0, 3], "concurrent registration yields one success and one rejection")
        check((root / "proposals" / "p" / "v1.json").is_file(), "registration metadata exists")


def test_missing_manifest_root_and_typed_state():
    with tempfile.TemporaryDirectory(prefix="council-a-missing-root-") as td:
        root = Path(td)
        review = root / "review"
        manifest = make_manifest(review, {"a.txt": "A\n"})
        proposal = root / "proposal.md"; proposal.write_text("# P\n", encoding="utf-8")
        r = run(root, "register", "p", "v1", str(proposal), "--title", "t",
                "--manifest", str(manifest), "--manifest-root", str(review))
        check(r.returncode == 0, "register with separate manifest root")
        review.rename(root / "review-moved")
        r = run(root, "verify", "p", "v1")
        check(r.returncode == 4, "missing manifest root is a controlled integrity error")
    with tempfile.TemporaryDirectory(prefix="council-a-typed-state-") as td:
        root = Path(td)
        (root / "state.json").write_text(json.dumps({
            "schema": 2, "phase": "idle", "active_proposal": None, "active_version": None, "round": "x"
        }), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "typed corrupt state rejected")
    for bad_state in [
        {"schema": 2, "phase": "idle", "active_proposal": "p", "active_version": "v1", "round": 0},
        {"schema": 2, "phase": "voting", "active_proposal": "p", "active_version": "v1", "round": 0,
         "manifest_sha256": "0" * 64, "deadline_at": "2026-12-20T00:00:00+00:00", "changes_requested": False},
    ]:
        with tempfile.TemporaryDirectory(prefix="council-a-bad-lifecycle-") as td:
            root = Path(td)
            (root / "state.json").write_text(json.dumps(bad_state), encoding="utf-8")
            r = run(root, "status")
            check(r.returncode == 4, "invalid lifecycle state rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-schema-bool-") as td:
        root = Path(td)
        (root / "state.json").write_text(json.dumps({
            "schema": True, "phase": "idle", "active_proposal": None, "active_version": None
        }), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "boolean schema discriminator rejected")


def test_corrupt_original_blocker():
    with tempfile.TemporaryDirectory(prefix="council-a-blocker-orig-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "x")
        bid = json.loads(r.stdout)["blocker_id"]
        (root / "records" / "p" / "v1" / "blockers" / f"{bid}.json").write_text("[]\n", encoding="utf-8")
        ev = root / "evidence" / "res.md"; ev.parent.mkdir(parents=True, exist_ok=True); ev.write_text("res\n", encoding="utf-8")
        r = run(root, "blocker", "resolve", "p", "v1", bid, "--resolved-by", "dsh", "--evidence", str(ev))
        check(r.returncode == 4, "resolution of corrupt original blocker rejected")


def test_block_ballot_without_blocker():
    with tempfile.TemporaryDirectory(prefix="council-a-block-ballot-lost-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = ballot(root, meta, "gpt", "block")
        check(r.returncode == 0, "block ballot accepted")
        bdir = root / "records" / "p" / "v1" / "blockers"
        blockers = sorted(bdir.glob("B-*.json"))
        check(len(blockers) == 1, "auto blocker created")
        blockers[0].unlink()
        r = run(root, "status")
        check(r.returncode == 4, "block ballot without linked blocker rejected")


def test_legacy_status_readability():
    with tempfile.TemporaryDirectory(prefix="council-a-legacy-") as td:
        root = Path(td)
        (root / "proposals" / "legacy").mkdir(parents=True)
        (root / "proposals" / "legacy" / "v1.md").write_text("# Legacy\n", encoding="utf-8")
        (root / "proposals" / "legacy" / "v1.json").write_text(json.dumps({
            "proposal_id": "legacy", "version": "v1", "title": "legacy", "baseline": "old",
            "sha256": "0" * 64, "file": "proposals/legacy/v1.md", "open_blockers": []
        }), encoding="utf-8")
        (root / "state.json").write_text(json.dumps({
            "schema": 1, "phase": "frozen", "active_proposal": "legacy", "active_version": "v1",
            "baseline": "old", "last_tally": None
        }), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 0, "legacy schema 1 status remains readable")
        r = run(root, "verify", "legacy", "v1")
        check(r.returncode == 3, "legacy proposal cannot be mutated by schema 2 verify")


def test_revision_bypass_rejected():
    with tempfile.TemporaryDirectory(prefix="council-a-revision-bypass-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat, vote in [("gpt", "request_changes"), ("dsh", "agree"), ("claude", "agree")]:
            ballot(root, meta, seat, vote)
        run(root, "tally", "p", "v1", "--finalize")
        st = state(root); st["changes_requested"] = False
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "cleared changes_requested rejected against failed tally")
    with tempfile.TemporaryDirectory(prefix="council-a-invalid-rc-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        ballot(root, meta, "gpt", "request_changes")
        ballot(root, meta, "dsh", "agree")
        ballot(root, meta, "claude", "agree")
        (root / "evidence" / "gpt.md").write_text("tampered\n", encoding="utf-8")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "invalid request_changes ballot fails finalize")
        check(state(root).get("changes_requested") is True, "invalid request_changes still requires revision")
        r = run(root, "open-vote", "p", "v1", "--deadline", (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        check(r.returncode == 3, "invalid request_changes cannot reopen vote")
    with tempfile.TemporaryDirectory(prefix="council-a-preview-ballot-deleted-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        ballot(root, meta, "gpt", "request_changes")
        ballot(root, meta, "dsh", "agree")
        ballot(root, meta, "claude", "agree")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "preview records request_changes")
        (root / "ballots" / "p" / "v1" / "round-1" / "gpt.json").unlink()
        r = run(root, "status")
        check(r.returncode == 4, "ballot deleted after preview rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-preview-invalid-ballot-deleted-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        ballot(root, meta, "gpt", "request_changes")
        ballot(root, meta, "dsh", "agree")
        ballot(root, meta, "claude", "agree")
        (root / "evidence" / "gpt.md").write_text("tampered\n", encoding="utf-8")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "preview records invalid request_changes ballot")
        (root / "ballots" / "p" / "v1" / "round-1" / "gpt.json").unlink()
        r = run(root, "status")
        check(r.returncode == 4, "deleted invalid request_changes ballot after preview rejected")


def test_tampered_finalize_and_prior_round():
    with tempfile.TemporaryDirectory(prefix="council-a-tamper-final-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 0, "finalize passes")
        tp = sorted((root / "records" / "p" / "v1" / "tallies").glob("tally-*.json"))[-1]
        rec = json.loads(tp.read_text(encoding="utf-8")); rec["votes"]["gpt"] = "block"; tp.write_text(json.dumps(rec), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "passing tally with block vote rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-prior-rc-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat, vote in [("gpt", "request_changes"), ("dsh", "agree"), ("claude", "agree")]:
            ballot(root, meta, seat, vote)
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "round 1 request_changes fails")
        st = state(root)
        st.update({"phase": "voting", "round": 2, "changes_requested": False,
                   "deadline_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()})
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "round 2 bypass after round 1 request_changes rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-reset-state-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 0, "finalize passes")
        st = state(root)
        st.update({"phase": "distribute", "round": 0, "deadline_at": None, "changes_requested": False})
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "reset to round 0 with existing finalize rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-vote-tamper-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat, vote in [("gpt", "request_changes"), ("dsh", "agree"), ("claude", "agree")]:
            ballot(root, meta, seat, vote)
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "request_changes finalize fails")
        tp = sorted((root / "records" / "p" / "v1" / "tallies").glob("tally-*.json"))[-1]
        rec = json.loads(tp.read_text(encoding="utf-8")); rec["votes"]["gpt"] = "abstain"; tp.write_text(json.dumps(rec), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "tally vote tamper against ballot rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-vote-eval-tamper-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat, vote in [("gpt", "request_changes"), ("dsh", "agree"), ("claude", "agree")]:
            ballot(root, meta, seat, vote)
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "request_changes finalize fails")
        tp = sorted((root / "records" / "p" / "v1" / "tallies").glob("tally-*.json"))[-1]
        rec = json.loads(tp.read_text(encoding="utf-8"))
        rec["votes"]["gpt"] = "abstain"
        for ev in rec["evaluated_ballots"]:
            if ev.get("seat") == "gpt":
                ev["vote"] = "abstain"
        tp.write_text(json.dumps(rec), encoding="utf-8")
        st = state(root); st["changes_requested"] = False
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "tally/evaluated tamper against ballot rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-tally-mode-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 0, "finalize passes")
        tp = sorted((root / "records" / "p" / "v1" / "tallies").glob("tally-*.json"))[-1]
        rec = json.loads(tp.read_text(encoding="utf-8")); rec["mode"] = "bogus"; tp.write_text(json.dumps(rec), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "corrupt tally mode rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-tally-identity-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 0, "finalize passes")
        tp = sorted((root / "records" / "p" / "v1" / "tallies").glob("tally-*.json"))[-1]
        rec = json.loads(tp.read_text(encoding="utf-8")); rec["proposal_sha256"] = "0" * 64; tp.write_text(json.dumps(rec), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "corrupt tally proposal digest rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-blocker-bypass-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "open")
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "open blocker blocks finalize")
        tp = sorted((root / "records" / "p" / "v1" / "tallies").glob("tally-*.json"))[-1]
        rec = json.loads(tp.read_text(encoding="utf-8")); rec["passed"] = True; rec["open_blockers"] = []; tp.write_text(json.dumps(rec), encoding="utf-8")
        st = state(root); st["phase"] = "frozen"; st["changes_requested"] = False
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "cleared open blockers with actual blocker rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-round-delete-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        rr = root / "records" / "p" / "v1" / "rounds" / "round-0001.json"
        rr.unlink()
        r = run(root, "status")
        check(r.returncode == 4, "missing round record rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-tally-deadline-tamper-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat, vote in [("gpt", "request_changes"), ("dsh", "agree"), ("claude", "agree")]:
            ballot(root, meta, seat, vote)
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 2, "request_changes finalize fails")
        tp = sorted((root / "records" / "p" / "v1" / "tallies").glob("tally-*.json"))[-1]
        rec = json.loads(tp.read_text(encoding="utf-8"))
        rec["deadline_at"] = "2000-01-01T00:00:00+00:00"
        rec["votes"]["gpt"] = "abstain"
        rec["evaluated_ballots"] = [x for x in rec["evaluated_ballots"] if x.get("seat") != "gpt"]
        tp.write_text(json.dumps(rec), encoding="utf-8")
        st = state(root); st["changes_requested"] = False
        (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "tally deadline tamper rejected against round record")


def test_deadline_after_evidence_hook():
    with tempfile.TemporaryDirectory(prefix="council-a-evidence-deadline-") as td:
        root = Path(td)
        meta = create_proposal(root)
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
        open_vote(root, deadline=deadline)
        env = dict(os.environ,
                   COUNCIL_ROOT=str(root),
                   COUNCIL_DIR=str(CLERK.parent),
                   PROP=meta["proposal_sha256"],
                   BASE=meta["manifest_sha256"],
                   EVID=str(root / "inputs" / "a.txt"))
        code = r'''
import os, sys
from datetime import datetime, timezone, timedelta
sys.path.insert(0, os.environ["COUNCIL_DIR"])
import council
start = datetime.now(timezone.utc)
late = {"flag": False}
def fake_now():
    return start + (timedelta(seconds=10) if late["flag"] else timedelta(0))
def fake_evidence(meta, raw):
    late["flag"] = True
    return {"path": raw, "sha256": "0" * 64}
council.now_dt = fake_now
council.evidence_info = fake_evidence
sys.argv = ["council.py", "ballot", "p", "v1", "gpt", "agree", "--round", "1",
            "--proposal-sha256", os.environ["PROP"],
            "--baseline-sha256", os.environ["BASE"],
            "--evidence", os.environ["EVID"]]
try:
    council.main()
except SystemExit as e:
    print("CHILD_RC", e.code)
'''
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=20)
        check(r.returncode == 0 and "CHILD_RC 3" in r.stdout, "deadline exceeded during evidence hashing rejected")


def test_ballot_round_type():
    with tempfile.TemporaryDirectory(prefix="council-a-round-type-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        for seat in ("gpt", "dsh", "claude"):
            bp = root / "ballots" / "p" / "v1" / "round-1" / f"{seat}.json"
            b = json.loads(bp.read_text(encoding="utf-8")); b["round"] = True; bp.write_text(json.dumps(b), encoding="utf-8")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "boolean ballot round does not pass")
        data = json.loads(r.stdout)
        check(len(data["invalid"]) == 3, "all boolean ballot rounds rejected")


def test_malformed_ballot_replacement_and_blocker_id_reuse():
    with tempfile.TemporaryDirectory(prefix="council-a-malformed-replace-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        bp = root / "ballots" / "p" / "v1" / "round-1" / "gpt.json"
        bp.parent.mkdir(parents=True, exist_ok=True); bp.write_text("{broken", encoding="utf-8")
        r = run(root, "tally", "p", "v1", "--preview")
        check(r.returncode == 2, "malformed ballot preview")
        bp.unlink()
        r = ballot(root, meta, "gpt", "agree")
        check(r.returncode == 4, "malformed ballot replacement blocked")
        r = run(root, "status")
        check(r.returncode == 4, "malformed ballot replacement after preview rejected")
    with tempfile.TemporaryDirectory(prefix="council-a-blocker-reuse-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "first")
        bid = json.loads(r.stdout)["blocker_id"]
        ev = root / "evidence" / "res.md"; ev.parent.mkdir(parents=True, exist_ok=True); ev.write_text("resolved\n", encoding="utf-8")
        run(root, "blocker", "resolve", "p", "v1", bid, "--resolved-by", "dsh", "--evidence", str(ev))
        (root / "records" / "p" / "v1" / "blockers" / f"{bid}.json").unlink()
        r = run(root, "blocker", "add", "p", "v1", "--owner", "dsh", "--condition", "second")
        check(r.returncode == 0, "add blocker after stale resolution")
        bid2 = json.loads(r.stdout)["blocker_id"]
        check(bid2 != bid, "blocker id not reused while resolution file remains")


def test_finalize_round_type():
    with tempfile.TemporaryDirectory(prefix="council-a-finalize-round-type-") as td:
        root = Path(td)
        meta = create_proposal(root)
        open_vote(root)
        for seat in ("gpt", "dsh", "claude"):
            ballot(root, meta, seat, "agree")
        r = run(root, "tally", "p", "v1", "--finalize")
        check(r.returncode == 0, "finalize passes")
        tdir = root / "records" / "p" / "v1" / "tallies"
        tp = sorted(tdir.glob("tally-*.json"))[-1]
        rec = json.loads(tp.read_text(encoding="utf-8")); rec["round"] = True; tp.write_text(json.dumps(rec), encoding="utf-8")
        r = run(root, "status")
        check(r.returncode == 4, "boolean finalize round rejected")


def main():
    test_happy_path()
    test_missing_and_rounds()
    test_deadline_and_blockers()
    test_blocker_resolution_after_failed_finalize()
    test_corrupt_resolution_after_freeze()
    test_deadline()
    test_deadline_boundary_in_tally()
    test_drift()
    test_concurrency_and_bad_records()
    test_path_validation()
    test_negative_votes_and_corruption()
    test_revision_flow()
    test_wrong_digests_and_metadata()
    test_interrupted_finalization_and_replay()
    test_corrupt_blocker_resolution()
    test_negative_votes_individual_and_dispatch_guard()
    test_concurrent_registration()
    test_missing_manifest_root_and_typed_state()
    test_corrupt_original_blocker()
    test_block_ballot_without_blocker()
    test_legacy_status_readability()
    test_revision_bypass_rejected()
    test_tampered_finalize_and_prior_round()
    test_deadline_after_evidence_hook()
    test_ballot_round_type()
    test_malformed_ballot_replacement_and_blocker_id_reuse()
    test_finalize_round_type()
    print("ALL BATCH A TESTS PASSED")


if __name__ == "__main__":
    main()
