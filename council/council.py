#!/usr/bin/env python3
"""Council clerk v2 (Batch A).

Record-only three-party council. No dispatch, no production actions.
See council/README.md for the operating contract.
"""
import argparse
import copy
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SEATS = ("gpt", "dsh", "claude")
VOTES = ("agree", "agree_with_notes", "request_changes", "block", "abstain")
PASS_VOTES = ("agree", "agree_with_notes")
PHASES = ("idle", "distribute", "question", "verify", "voting", "frozen", "escalated")
ROOT = Path(os.environ.get("COUNCIL_ROOT", "/root/multi-harness/council")).resolve()
STATE_PATH = ROOT / "state.json"
LOCK_PATH = ROOT / ".lock"
HEX_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VER_RE = re.compile(r"^v[1-9][0-9]*$")
BLOCKER_RE = re.compile(r"^B-[0-9]{4,}$")
EVENT_SCHEMA = 1
STATUS_SCHEMA = 1
EVENT_TYPES = (
    "snapshot", "register", "open-vote", "ballot",
    "blocker-add", "blocker-resolve", "tally", "recover",
)
EVENT_STATE_FIELDS = ("last_event_seq", "last_event_id", "last_event_sha256")


def default_reason_code(code):
    return {
        2: "TALLY_NOT_PASSED",
        3: "INVALID_REQUEST",
        4: "STATE_INTEGRITY_FAILURE",
        5: "LOCK_TIMEOUT",
        6: "EVIDENCE_POLICY",
    }.get(code, "ERROR")


class CouncilError(Exception):
    def __init__(self, code, message, reason_code=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason_code = reason_code or default_reason_code(code)


def fail(code, message, reason_code=None):
    raise CouncilError(code, message, reason_code)


def now_dt():
    return datetime.now(timezone.utc)


def now_iso():
    return now_dt().isoformat(timespec="seconds")


def parse_iso(value, label="timestamp"):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        fail(3, f"invalid {label}: {value!r}")
    if dt.tzinfo is None:
        fail(3, f"{label} must include timezone: {value!r}")
    return dt.astimezone(timezone.utc)


def ensure_root():
    ROOT.mkdir(parents=True, exist_ok=True)


def validate_id(value):
    if not ID_RE.fullmatch(value or ""):
        fail(3, f"invalid proposal id: {value!r}", "INVALID_IDENTIFIER")
    return value


def validate_version(value):
    if not VER_RE.fullmatch(value or ""):
        fail(3, f"invalid version: {value!r}; use v1, v2, ...", "INVALID_IDENTIFIER")
    return value


def version_number(value):
    if not isinstance(value, str) or not VER_RE.fullmatch(value):
        return None
    return int(value[1:])


def versions_for_pid(pid):
    names = set()
    pdir = ROOT / "proposals" / pid
    if pdir.exists():
        for f in pdir.iterdir():
            if f.is_file():
                m = re.match(r"^(v[0-9]+)\.", f.name)
                if m:
                    names.add(m.group(1))
    for sub in ("records", "ballots"):
        d = ROOT / sub / pid
        if d.exists():
            for child in d.iterdir():
                if child.is_dir() and re.fullmatch(r"v[0-9]+", child.name):
                    names.add(child.name)
    bad = sorted(n for n in names if not VER_RE.fullmatch(n))
    if bad:
        fail(4, "noncanonical historical version(s) present: " + ", ".join(bad) + "; migration required",
             "INVALID_RECORD_SCHEMA")
    return sorted(names, key=lambda v: version_number(v))


def validate_seat(value):
    if value not in SEATS:
        fail(3, f"unknown seat: {value!r}", "INVALID_IDENTIFIER")
    return value


def validate_vote(value):
    if value not in VOTES:
        fail(3, f"unknown vote: {value!r}", "INVALID_IDENTIFIER")
    return value


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_bytes(path, data, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        if exclusive:
            try:
                os.link(tmp, path)
            except FileExistsError:
                fail(3, f"immutable record already exists: {path}")
        else:
            os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def json_bytes(obj):
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_json(path, obj, exclusive=False):
    write_bytes(path, json_bytes(obj), exclusive=exclusive)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        fail(4, f"missing file: {path}")
    except Exception as e:
        fail(4, f"corrupt JSON in {path}: {type(e).__name__}")


@contextmanager
def mutation_lock(timeout=10.0):
    ensure_root()
    f = open(LOCK_PATH, "a+")
    deadline = time.time() + timeout
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > deadline:
                    fail(5, "council mutation lock timeout")
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()


def default_state():
    return {
        "schema": 2,
        "framework": "three-party-council",
        "phase": "idle",
        "active_proposal": None,
        "active_version": None,
        "manifest_sha256": None,
        "round": 0,
        "failed_rounds": 0,
        "deadline_at": None,
        "last_tally": None,
        "last_tally_attempt": None,
        "changes_requested": False,
        "updated_at": now_iso(),
    }


def validate_state(state):
    schema = state.get("schema")
    if type(schema) is not int or schema not in (1, 2):
        fail(4, f"unsupported state schema: {schema!r}")
    if state.get("phase") not in PHASES:
        fail(4, f"invalid state phase: {state.get('phase')!r}")
    active, ver = state.get("active_proposal"), state.get("active_version")
    if (active is None) != (ver is None):
        fail(4, "state has proposal/version mismatch")
    if active is not None:
        if not isinstance(active, str) or not ID_RE.fullmatch(active):
            fail(4, "state active proposal is invalid")
        if not isinstance(ver, str) or not VER_RE.fullmatch(ver):
            fail(4, "state active version is invalid")
    if active is None and state.get("phase") != "idle":
        fail(4, "state has phase without an active proposal")
    if active is not None and state.get("phase") == "idle":
        fail(4, "state is idle but still has an active proposal")
    if schema != 2:
        return
    if active is not None and not isinstance(state.get("manifest_sha256"), str):
        fail(4, "state manifest_sha256 must be a string")
    round_no = state.get("round", 0)
    if type(round_no) is not int or round_no < 0 or round_no > 3:
        fail(4, "state round must be an integer between 0 and 3")
    if state.get("phase") in ("voting", "question", "frozen", "escalated") and round_no < 1:
        fail(4, f"state phase {state.get('phase')!r} requires round >= 1")
    if state.get("phase") == "voting" and not state.get("deadline_at"):
        fail(4, "state voting phase requires deadline_at")
    if state.get("phase") == "voting" and not isinstance(state.get("deadline_at"), str):
        fail(4, "state deadline_at must be a string")
    if not isinstance(state.get("changes_requested", False), bool):
        fail(4, "state changes_requested must be boolean")
    failed_rounds = state.get("failed_rounds", 0)
    if type(failed_rounds) is not int or failed_rounds < 0:
        fail(4, "state failed_rounds must be a non-negative integer")
    return


def validate_finalize_result(rec):
    votes = rec.get("votes")
    missing = rec.get("missing")
    invalid = rec.get("invalid")
    open_blockers = rec.get("open_blockers")
    if (not isinstance(votes, dict) or not all(isinstance(k, str) and k in SEATS for k in votes)
            or not all(v in VOTES for v in votes.values())):
        fail(4, "finalize tally votes are malformed")
    if not all(isinstance(x, list) for x in (missing, invalid, open_blockers)):
        fail(4, "finalize tally missing/invalid/blockers must be lists")
    expected = (
        not missing and not invalid and not open_blockers
        and all(votes.get(s) in PASS_VOTES for s in SEATS)
    )
    if rec.get("passed") is not expected:
        fail(4, "finalize tally passed flag is inconsistent with its content")
    evaluated = rec.get("evaluated_ballots")
    if not isinstance(evaluated, list):
        fail(4, "finalize tally evaluated_ballots must be a list")
    eval_votes = {}
    for item in evaluated:
        if not isinstance(item, dict):
            fail(4, "finalize tally evaluated ballot entry is malformed")
        seat = item.get("seat")
        vote = item.get("vote")
        ballot = item.get("ballot")
        ballot_sha = item.get("ballot_sha256")
        if seat not in SEATS or seat in eval_votes or vote not in VOTES:
            fail(4, "finalize tally evaluated ballot metadata is invalid")
        if not isinstance(ballot, str) or not isinstance(ballot_sha, str):
            fail(4, "finalize tally evaluated ballot path/hash is invalid")
        try:
            assert sha256_file(Path(ballot)) == ballot_sha
            b = read_json(Path(ballot))
        except Exception:
            fail(4, "finalize tally evaluated ballot is missing or changed")
        if not isinstance(b, dict) or b.get("seat") != seat or b.get("vote") != vote:
            fail(4, "finalize tally evaluated ballot does not match its record")
        eval_votes[seat] = vote
    if votes != eval_votes:
        fail(4, "finalize tally votes do not match evaluated ballots")


def validate_tally_blocker_ref(meta, ref, p):
    if isinstance(ref, dict):
        bid = ref.get("blocker_id")
        ver = ref.get("version", meta["version"])
    else:
        bid = ref
        ver = meta["version"]
    if not isinstance(bid, str) or not BLOCKER_RE.fullmatch(bid):
        fail(4, f"tally records an invalid blocker id: {p}")
    if not isinstance(ver, str) or not VER_RE.fullmatch(ver):
        fail(4, f"tally records an invalid blocker version: {p}")
    original = blockers_dir(meta["proposal_id"], ver) / f"{bid}.json"
    if not original.is_file():
        fail(4, f"tally references a missing blocker record: {bid}")
    row = read_json(original)
    if (not isinstance(row, dict) or row.get("schema") != 2
            or row.get("blocker_id") != bid
            or row.get("proposal_id") != meta["proposal_id"]
            or row.get("version") != ver
            or row.get("owner") not in SEATS):
        fail(4, f"tally references a corrupted blocker record: {bid}")


def validate_record_references(meta, rec, p):
    for recorded in rec.get("open_blockers") or []:
        validate_tally_blocker_ref(meta, recorded, p)
    for invalid_entry in rec.get("invalid") or []:
        if not isinstance(invalid_entry, dict):
            continue
        if invalid_entry.get("type") == "blocker" or invalid_entry.get("blocker_id"):
            validate_tally_blocker_ref(meta, invalid_entry, p)
        elif invalid_entry.get("seat") in SEATS:
            seat = invalid_entry["seat"]
            bp = ballot_path(meta["proposal_id"], meta["version"], rec.get("round"), seat)
            if not bp.is_file():
                fail(4, f"tally references a deleted invalid ballot: {seat}")
            expected = invalid_entry.get("ballot_sha256")
            if expected is not None and sha256_file(bp) != expected:
                fail(4, f"tally references a changed invalid ballot: {seat}")


def load_round_record(pid, ver, round_no):
    p = round_record_path(pid, ver, round_no)
    if not p.is_file():
        fail(4, f"round record missing: {pid} {ver} round {round_no}")
    rec = read_json(p)
    if (not isinstance(rec, dict) or rec.get("schema") != 2
            or rec.get("proposal_id") != pid or rec.get("version") != ver
            or type(rec.get("round")) is not int or rec.get("round") != round_no):
        fail(4, f"corrupt round record: {p}")
    try:
        parse_iso(rec.get("deadline_at"), "round deadline")
    except CouncilError:
        fail(4, f"corrupt round deadline: {p}")
    return rec


def ballot_event_votes(pid, ver, round_no):
    votes = {}
    for ev in load_events(pid, ver):
        if ev.get("type") == "snapshot":
            for item in (ev.get("payload") or {}).get("ballots") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("round") != round_no:
                    continue
                seat = item.get("seat")
                if seat in SEATS and item.get("vote") in VOTES:
                    votes[seat] = item["vote"]
            continue
        if ev.get("type") != "ballot":
            continue
        p = ev.get("payload") or {}
        if p.get("round") != round_no:
            continue
        seat = p.get("seat")
        if seat in SEATS and p.get("vote") in VOTES:
            votes[seat] = p["vote"]
    return votes


def round_has_request_changes(meta, round_no):
    event_votes = ballot_event_votes(meta["proposal_id"], meta["version"], round_no)
    refs = event_record_maps(meta["proposal_id"], meta["version"])
    ballot_refs = refs["ballots"] if refs is not None else {}
    for seat in SEATS:
        if seat in event_votes:
            if event_votes[seat] == "request_changes":
                return True
            continue
        bp = ballot_path(meta["proposal_id"], meta["version"], round_no, seat)
        ref_sha = ballot_refs.get(rel_root(bp))
        if ref_sha is not None:
            if not bp.is_file() or sha256_file(bp) != ref_sha:
                # 旧 snapshot 未保存原始 vote，记录缺失/改写时按必须修订处理（fail-closed）。
                return True
        if not bp.is_file():
            continue
        try:
            b = read_json(bp)
        except CouncilError:
            continue
        if isinstance(b, dict) and b.get("vote") == "request_changes":
            return True
    return False


def validate_block_ballot_links(meta):
    bdir = ROOT / "ballots" / meta["proposal_id"] / meta["version"]
    if not bdir.exists():
        return
    for bp in bdir.glob("round-*/*.json"):
        try:
            rec = read_json(bp)
        except CouncilError:
            continue
        if not isinstance(rec, dict) or rec.get("schema") != 2 or rec.get("vote") != "block":
            continue
        if rec.get("proposal_id") != meta["proposal_id"] or rec.get("version") != meta["version"]:
            fail(4, f"block ballot identity mismatch: {bp}")
        bsha = sha256_file(bp)
        linked = False
        for p in blockers_dir(meta["proposal_id"], meta["version"]).glob("B-*.json"):
            if p.name.endswith(".resolve.json"):
                continue
            row = read_json(p)
            src = row.get("source") if isinstance(row, dict) else None
            if (isinstance(src, dict) and src.get("type") == "ballot"
                    and src.get("ballot") == str(bp)
                    and src.get("ballot_sha256") == bsha):
                linked = True
                break
        if not linked:
            fail(4, f"block ballot has no linked blocker: {bp}")


def validate_state_consistency(state):
    if state.get("schema") != 2:
        return
    pid, ver = state.get("active_proposal"), state.get("active_version")
    if not pid or not ver:
        return
    tdir = tallies_dir(pid, ver)
    round_no = state.get("round")
    finals_by_round = {}
    meta = load_meta(pid, ver)
    validate_block_ballot_links(meta)
    if type(round_no) is int and round_no > 0:
        rr = load_round_record(pid, ver, round_no)
        if state.get("deadline_at") != rr.get("deadline_at"):
            fail(4, "state deadline does not match the current round record")
    if tdir.exists():
        for p in sorted(tdir.glob("tally-*.json")):
            rec = read_json(p)
            if not isinstance(rec, dict):
                fail(4, f"corrupt tally record: {p}")
            if rec.get("mode") not in ("preview", "finalize"):
                fail(4, f"corrupt tally mode: {p}")
            if rec.get("proposal_id") != pid or rec.get("version") != ver:
                fail(4, f"tally record identity mismatch: {p}")
            if type(rec.get("round")) is not int:
                fail(4, f"corrupt tally round: {p}")
            validate_finalize_result(rec)
            validate_record_references(meta, rec, p)
            if rec.get("mode") == "finalize":
                if type(rec.get("round")) is not int:
                    fail(4, f"corrupt finalize tally round: {p}")
                if not isinstance(rec.get("passed"), bool):
                    fail(4, f"corrupt finalize tally result: {p}")
                if rec.get("proposal_sha256") != meta.get("proposal_sha256"):
                    fail(4, f"finalize tally proposal digest mismatch: {p}")
                if rec.get("baseline_sha256") != meta.get("manifest_sha256"):
                    fail(4, f"finalize tally baseline digest mismatch: {p}")
                if rec.get("identity_assurance") != meta.get("identity_assurance", "declared"):
                    fail(4, f"finalize tally identity assurance mismatch: {p}")
                rr = load_round_record(pid, ver, rec["round"])
                if rec.get("deadline_at") != rr.get("deadline_at"):
                    fail(4, f"finalize tally deadline does not match round record: {p}")
                missing, invalid, votes, evaluated = inspect_ballots(
                    meta, {"deadline_at": rr.get("deadline_at")}, rec["round"]
                )
                if rec.get("missing") != missing or rec.get("votes") != votes:
                    fail(4, f"finalize tally does not match current ballots: {p}")
                rec_eval = {
                    (x.get("seat"), x.get("vote"), x.get("ballot"), x.get("ballot_sha256"))
                    for x in rec.get("evaluated_ballots") or [] if isinstance(x, dict)
                }
                current_eval = {
                    (x.get("seat"), x.get("vote"), x.get("ballot"), x.get("ballot_sha256"))
                    for x in evaluated
                }
                if rec_eval != current_eval:
                    fail(4, f"finalize tally evaluated ballots do not match current ballots: {p}")
                open_blockers, blocker_invalid = inspect_blockers(
                    meta, blockers_dir(pid, ver)
                )
                if rec.get("passed") is True:
                    # A frozen decision must still have no open or invalid blocker.
                    # Failed finalizations may legitimately be followed by blocker
                    # resolution/addition in a later round.
                    if open_blockers or blocker_invalid:
                        fail(4, f"frozen finalize has open or invalid blockers: {p}")
                finals_by_round.setdefault(rec["round"], []).append((p, rec))
    if finals_by_round and (round_no == 0 or max(finals_by_round) > round_no):
        fail(4, "finalize tally exists for a later round than the current state")
    finals = finals_by_round.get(round_no, [])
    if len(finals) > 1:
        fail(4, "multiple finalize tally attempts exist for the current round; recovery required")
    if type(round_no) is int:
        for prior_round in range(1, round_no):
            prior = finals_by_round.get(prior_round, [])
            if len(prior) != 1:
                fail(4, f"round {prior_round} has no unique finalize tally")
            if prior[0][1].get("passed") is not False:
                fail(4, f"prior round {prior_round} passed; state cannot have advanced")
            votes = prior[0][1].get("votes") or {}
            if round_has_request_changes(meta, prior_round):
                fail(4, f"prior round {prior_round} requested changes; revision is required")
    if state.get("phase") == "frozen":
        if not finals or finals[0][1].get("passed") is not True:
            fail(4, "state is frozen but no passing finalize tally exists")
    elif finals:
        failed_total = state.get("failed_rounds")
        if type(failed_total) is not int:
            failed_total = round_no if type(round_no) is int else 0
        expected = "frozen" if finals[0][1].get("passed") else (
            "escalated" if failed_total >= 3 else "question"
        )
        if state.get("phase") != expected:
            fail(4, f"finalize tally implies phase {expected!r} but state is {state.get('phase')!r}")
    elif state.get("phase") in ("question", "escalated"):
        fail(4, f"state phase {state.get('phase')!r} has no finalize tally")
    if finals:
        rec = finals[0][1]
        expected_changes = round_has_request_changes(meta, round_no) if rec.get("passed") is False else False
        if state.get("changes_requested") is not expected_changes:
            fail(4, "state changes_requested does not match the finalize tally")
    elif state.get("changes_requested") is True:
        fail(4, "changes_requested is true without a failed finalize tally")


def load_state():
    if not STATE_PATH.exists():
        for sub in ("proposals", "ballots", "records"):
            d = ROOT / sub
            if d.exists() and any(d.iterdir()):
                fail(4, f"incomplete council state: state.json missing but {sub}/ is not empty")
        return default_state()
    state = read_json(STATE_PATH)
    if not isinstance(state, dict):
        fail(4, "state.json is not an object")
    validate_state(state)
    if state.get("phase") == "idle":
        for sub in ("proposals", "ballots", "records"):
            d = ROOT / sub
            if d.exists() and any(d.iterdir()):
                fail(4, f"incomplete council state: idle state.json but {sub}/ is not empty")
    validate_state_events(state)
    validate_state_consistency(state)
    return state


def save_state(state, timestamp=None):
    ensure_state_failed_rounds(state)
    state["updated_at"] = timestamp or now_iso()
    write_json(STATE_PATH, state, exclusive=False)


def proposal_path(pid, ver):
    return ROOT / "proposals" / pid / f"{ver}.md"


def meta_path(pid, ver):
    return ROOT / "proposals" / pid / f"{ver}.json"


def manifest_path(pid, ver):
    return ROOT / "proposals" / pid / f"{ver}.manifest"


def ballot_path(pid, ver, round_no, seat):
    return ROOT / "ballots" / pid / ver / f"round-{round_no}" / f"{seat}.json"


def blockers_dir(pid, ver):
    return ROOT / "records" / pid / ver / "blockers"


def tallies_dir(pid, ver):
    return ROOT / "records" / pid / ver / "tallies"


def round_record_path(pid, ver, round_no):
    return ROOT / "records" / pid / ver / "rounds" / f"round-{int(round_no):04d}.json"


def events_dir(pid, ver):
    return ROOT / "records" / pid / ver / "events"


def event_path(pid, ver, seq):
    return events_dir(pid, ver) / f"event-{int(seq):06d}.json"


def rel_root(path):
    try:
        return str(Path(path).relative_to(ROOT))
    except ValueError:
        return str(path)


def canonical_bytes(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def event_digest(ev):
    body = {k: v for k, v in ev.items() if k != "digest"}
    return sha256_bytes(canonical_bytes(body))


def state_without_event_fields(state):
    return {k: v for k, v in state.items() if k not in EVENT_STATE_FIELDS}


def validate_event(ev, expected_seq, expected_prev, pid, ver):
    if not isinstance(ev, dict):
        fail(4, "event record is not an object")
    if ev.get("schema") != EVENT_SCHEMA:
        fail(4, f"unsupported event schema: {ev.get('schema')!r}")
    if type(ev.get("seq")) is not int or ev.get("seq") != expected_seq:
        fail(4, f"event sequence mismatch: expected {expected_seq}, got {ev.get('seq')!r}")
    if ev.get("event_id") != f"E-{expected_seq:06d}":
        fail(4, f"event id mismatch at seq {expected_seq}")
    if ev.get("type") not in EVENT_TYPES:
        fail(4, f"unknown event type: {ev.get('type')!r}")
    if ev.get("proposal_id") != pid or ev.get("version") != ver:
        fail(4, f"event identity mismatch at seq {expected_seq}")
    if ev.get("prev_sha256") != expected_prev:
        fail(4, f"event chain mismatch at seq {expected_seq}")
    try:
        parse_iso(ev.get("at"), "event timestamp")
    except CouncilError:
        fail(4, f"invalid event timestamp at seq {expected_seq}")
    if not isinstance(ev.get("payload"), dict):
        fail(4, f"event payload must be an object at seq {expected_seq}")
    if ev.get("digest") != event_digest(ev):
        fail(4, f"event digest mismatch at seq {expected_seq}")
    return ev


def load_events(pid, ver):
    validate_id(pid)
    validate_version(ver)
    d = events_dir(pid, ver)
    if not d.exists():
        return []
    files = sorted(d.glob("event-*.json"))
    events = []
    prev = None
    for seq, p in enumerate(files, 1):
        expected = event_path(pid, ver, seq)
        if p != expected:
            fail(4, f"event sequence gap or unexpected file: {p.name}")
        ev = validate_event(read_json(p), seq, prev, pid, ver)
        events.append(ev)
        prev = ev["digest"]
    return events


def infer_failed_rounds_from_state(snapshot_state):
    if not isinstance(snapshot_state, dict):
        return 0
    round_no = snapshot_state.get("round")
    if type(round_no) is not int:
        return 0
    phase = snapshot_state.get("phase")
    if phase == "question":
        return max(0, round_no)
    if phase in ("voting", "frozen"):
        return max(0, round_no - 1)
    if phase == "escalated":
        return max(0, round_no)
    return 0


def version_final_failed_rounds(pid, ver, cache=None):
    cache = {} if cache is None else cache
    if ver in cache:
        return cache[ver]
    events = load_events(pid, ver)
    if not events:
        fail(4, f"prior version has no event history: {ver}")
    versions = versions_for_pid(pid)
    cur_num = version_number(ver)
    lower = [v for v in versions if version_number(v) is not None
             and cur_num is not None and version_number(v) < cur_num]
    prev_final = version_final_failed_rounds(pid, lower[-1], cache) if lower else 0
    first = events[0]
    p = first.get("payload") or {}
    failed = prev_final
    if first.get("type") == "register":
        value = p.get("failed_rounds")
        failed = value if type(value) is int else prev_final
        rest = events[1:]
    elif first.get("type") == "snapshot":
        snap = p.get("state") if isinstance(p.get("state"), dict) else {}
        value = snap.get("failed_rounds")
        failed = value if type(value) is int else prev_final + infer_failed_rounds_from_state(snap)
        rest = events[1:]
    else:
        rest = events
    for ev in rest:
        if ev.get("type") == "tally":
            payload = ev.get("payload") or {}
            if payload.get("mode") == "finalize":
                value = payload.get("failed_rounds_after")
                if type(value) is int:
                    failed = value
                elif payload.get("passed") is False:
                    failed += 1
    cache[ver] = failed
    return failed


def prior_version_failed_rounds(pid, ver):
    versions = versions_for_pid(pid)
    cur_num = version_number(ver)
    lower = [v for v in versions if version_number(v) is not None
             and cur_num is not None and version_number(v) < cur_num]
    if not lower:
        return 0
    return version_final_failed_rounds(pid, lower[-1], {})


def effective_failed_rounds(state, pid, ver):
    value = state.get("failed_rounds")
    if type(value) is int:
        return value
    return prior_version_failed_rounds(pid, ver) + infer_failed_rounds_from_state(state)


def ensure_state_failed_rounds(state):
    if state.get("schema") != 2 or type(state.get("failed_rounds")) is int:
        return
    pid = state.get("active_proposal")
    ver = state.get("active_version")
    if isinstance(pid, str) and isinstance(ver, str) and pid and ver:
        state["failed_rounds"] = effective_failed_rounds(state, pid, ver)


def apply_event_to_state(state, ev, failed_base=None):
    t = ev["type"]
    p = ev.get("payload") or {}
    if t == "snapshot":
        snap = p.get("state")
        if not isinstance(snap, dict):
            fail(4, "snapshot event state is not an object")
        state = copy.deepcopy(snap)
        if type(state.get("failed_rounds")) is not int:
            state["failed_rounds"] = failed_base if type(failed_base) is int else 0
    elif t == "register":
        state = default_state()
        base_failed = p.get("failed_rounds")
        if type(base_failed) is not int:
            base_failed = failed_base if type(failed_base) is int else 0
        state.update({
            "schema": 2,
            "phase": "distribute",
            "active_proposal": ev["proposal_id"],
            "active_version": ev["version"],
            "manifest_sha256": p.get("manifest_sha256"),
            "round": 0,
            "failed_rounds": base_failed,
            "deadline_at": None,
            "last_tally": None,
            "last_tally_attempt": None,
            "changes_requested": False,
        })
    elif t == "open-vote":
        if type(p.get("round")) is not int or p.get("round") < 1 or not isinstance(p.get("deadline_at"), str):
            fail(4, "open-vote event payload is malformed")
        state.update({"phase": "voting", "round": p["round"], "deadline_at": p["deadline_at"]})
    elif t == "tally":
        if p.get("mode") == "finalize":
            if type(p.get("failed_rounds_after")) is int:
                failed_after = p["failed_rounds_after"]
                phase_after = p.get("phase_after")
            else:
                failed_after = state.get("failed_rounds", 0) + (0 if p.get("passed") else 1)
                phase_after = "frozen" if p.get("passed") else ("escalated" if failed_after >= 3 else "question")
            if phase_after not in PHASES:
                fail(4, "finalize tally event phase is invalid")
            state.update({
                "phase": phase_after,
                "changes_requested": bool(p.get("changes_requested_after")),
                "failed_rounds": failed_after,
                "last_tally": copy.deepcopy(p.get("last_tally")),
                "last_tally_attempt": p.get("last_tally_attempt"),
            })
    elif t in ("ballot", "blocker-add", "blocker-resolve", "recover"):
        pass
    else:
        fail(4, f"unsupported event type: {t}")
    state["last_event_seq"] = ev["seq"]
    state["last_event_id"] = ev["event_id"]
    state["last_event_sha256"] = ev["digest"]
    state["updated_at"] = ev["at"]
    return state


def replay_events(pid, ver):
    events = load_events(pid, ver)
    if not events:
        return None, []
    failed_base = None
    first = events[0]
    first_payload = first.get("payload") or {}
    if first.get("type") == "register" and type(first_payload.get("failed_rounds")) is not int:
        failed_base = prior_version_failed_rounds(pid, ver)
    elif first.get("type") == "snapshot":
        snap_state = first_payload.get("state")
        if isinstance(snap_state, dict) and type(snap_state.get("failed_rounds")) is not int:
            failed_base = prior_version_failed_rounds(pid, ver) + infer_failed_rounds_from_state(snap_state)
    state = default_state()
    for ev in events:
        state = apply_event_to_state(state, ev, failed_base=failed_base)
    try:
        validate_state(state)
    except CouncilError as e:
        fail(4, "replayed state is invalid: " + e.message)
    return state, events


def normalized_state_for_compare(state):
    value = dict(state)
    if value.get("schema") == 2 and "failed_rounds" not in value:
        value["failed_rounds"] = 0
    return value


def open_proposals(exclude_pid=None):
    pids = set()
    for sub in ("proposals", "records", "ballots"):
        d = ROOT / sub
        if d.exists():
            for child in d.iterdir():
                if child.is_dir():
                    pids.add(child.name)
    result = []
    for pid in sorted(pids):
        if exclude_pid is not None and pid == exclude_pid:
            continue
        versions = versions_for_pid(pid)
        if not versions:
            continue
        ver = versions[-1]
        evs = load_events(pid, ver)
        if not evs:
            result.append({"proposal_id": pid, "version": ver, "phase": "unknown"})
            continue
        st, _ = replay_events(pid, ver)
        if st.get("phase") in ("distribute", "question", "verify", "voting", "escalated"):
            result.append({"proposal_id": pid, "version": ver, "phase": st.get("phase")})
    return result


def validate_state_events(state):
    if state.get("schema") != 2:
        return
    pid, ver = state.get("active_proposal"), state.get("active_version")
    if not pid or not ver:
        return
    events = load_events(pid, ver)
    has_fields = any(k in state for k in EVENT_STATE_FIELDS)
    if not events and has_fields:
        fail(4, "state references event history but no events exist")
    cur_num = version_number(ver)
    newer = [v for v in versions_for_pid(pid) if version_number(v) is not None
             and cur_num is not None and version_number(v) > cur_num]
    if newer:
        fail(4, f"state points at superseded version {ver}; latest is {newer[-1]}; run: council recover --dry-run")
    others = open_proposals(exclude_pid=pid)
    if others:
        desc = ", ".join(f"{o['proposal_id']}/{o['version']}({o['phase']})" for o in others)
        fail(4, f"other open proposal(s) exist: {desc}; state points at {pid}/{ver}; run: council recover --dry-run")
    if not events:
        derived = prior_version_failed_rounds(pid, ver) + infer_failed_rounds_from_state(state)
        current = state.get("failed_rounds")
        if type(current) is int:
            if current != derived:
                fail(4, "state failed_rounds conflicts with trusted history; run: council recover --dry-run")
        else:
            state["failed_rounds"] = derived
        return
    reconstructed, _ = replay_events(pid, ver)
    if normalized_state_for_compare(reconstructed) != normalized_state_for_compare(state):
        fail(4, "state.json does not match event history; run: council recover --dry-run")


def append_event(pid, ver, etype, payload, at=None):
    events = load_events(pid, ver)
    seq = len(events) + 1
    ev = {
        "schema": EVENT_SCHEMA,
        "seq": seq,
        "event_id": f"E-{seq:06d}",
        "type": etype,
        "proposal_id": pid,
        "version": ver,
        "at": at or now_iso(),
        "prev_sha256": events[-1]["digest"] if events else None,
        "payload": payload,
    }
    ev["digest"] = event_digest(ev)
    write_json(event_path(pid, ver, seq), ev, exclusive=True)
    return ev


def commit_event(state, pid, ver, etype, payload, bootstrap=False, at=None):
    ensure_state_failed_rounds(state)
    if bootstrap and state.get("schema") == 2 and not state.get("last_event_seq") and not load_events(pid, ver):
        snap_payload = {
            "state": state_without_event_fields(state),
            "records": record_inventory(pid, ver),
            "ballots": snapshot_ballot_entries(pid, ver),
            "provenance": "legacy-schema-2-snapshot",
        }
        snap = append_event(pid, ver, "snapshot", snap_payload, at=at)
        state["last_event_seq"] = snap["seq"]
        state["last_event_id"] = snap["event_id"]
        state["last_event_sha256"] = snap["digest"]
    ev = append_event(pid, ver, etype, payload, at=at)
    state["last_event_seq"] = ev["seq"]
    state["last_event_id"] = ev["event_id"]
    state["last_event_sha256"] = ev["digest"]
    save_state(state, ev["at"])
    return ev


def record_inventory(pid, ver):
    inv = {}
    bdir = ROOT / "ballots" / pid / ver
    if bdir.exists():
        for p in sorted(bdir.glob("round-*/*.json")):
            if p.is_file():
                inv[rel_root(p)] = sha256_file(p)
    rdir = ROOT / "records" / pid / ver
    for sub in ("rounds", "blockers", "tallies"):
        d = rdir / sub
        if d.exists():
            for p in sorted(d.glob("*.json")):
                if p.is_file():
                    inv[rel_root(p)] = sha256_file(p)
    return [{"path": k, "sha256": v} for k, v in sorted(inv.items())]


def snapshot_ballot_entries(pid, ver):
    entries = []
    bdir = ROOT / "ballots" / pid / ver
    if not bdir.exists():
        return entries
    for bp in sorted(bdir.glob("round-*/*.json")):
        if not bp.is_file():
            continue
        try:
            b = read_json(bp)
        except CouncilError:
            b = None
        if not isinstance(b, dict):
            b = {}
        entries.append({
            "path": rel_root(bp),
            "sha256": sha256_file(bp),
            "seat": b.get("seat"),
            "round": b.get("round"),
            "vote": b.get("vote"),
        })
    return entries


def _event_ref(payload, path_key, sha_key, refs, problems):
    relp = payload.get(path_key)
    if relp is None:
        return
    sha = payload.get(sha_key)
    if not isinstance(relp, str) or not isinstance(sha, str) or not HEX_RE.fullmatch(sha):
        problems.append(f"event payload has invalid {path_key}/{sha_key}")
        return
    if relp in refs and refs[relp] != sha:
        problems.append(f"conflicting event references for {relp}")
    refs[relp] = sha


def audit_event_records(pid, ver, events):
    refs = {}
    problems = []
    for ev in events:
        t = ev["type"]
        p = ev.get("payload") or {}
        if t == "snapshot":
            inv = p.get("records")
            if inv is None:
                continue
            if not isinstance(inv, list):
                problems.append("snapshot records inventory is not a list")
                continue
            for item in inv:
                if (not isinstance(item, dict) or not isinstance(item.get("path"), str)
                        or not isinstance(item.get("sha256"), str)):
                    problems.append("snapshot records inventory entry is invalid")
                    continue
                if item["path"] in refs and refs[item["path"]] != item["sha256"]:
                    problems.append(f"conflicting event references for {item['path']}")
                refs[item["path"]] = item["sha256"]
        elif t == "open-vote":
            _event_ref(p, "round_path", "round_sha256", refs, problems)
        elif t == "ballot":
            _event_ref(p, "ballot_path", "ballot_sha256", refs, problems)
            if p.get("blocker_path") is not None:
                _event_ref(p, "blocker_path", "blocker_sha256", refs, problems)
        elif t == "blocker-add":
            _event_ref(p, "blocker_path", "blocker_sha256", refs, problems)
        elif t == "blocker-resolve":
            _event_ref(p, "resolution_path", "resolution_sha256", refs, problems)
        elif t == "tally":
            _event_ref(p, "tally_path", "tally_sha256", refs, problems)
    actual = {item["path"]: item["sha256"] for item in record_inventory(pid, ver)}
    for path, sha in refs.items():
        p = ROOT / path
        if not p.is_file():
            problems.append(f"event-referenced record missing: {path}")
        elif sha256_file(p) != sha:
            problems.append(f"event-referenced record changed: {path}")
    for path in sorted(actual):
        if path not in refs:
            problems.append(f"record not referenced by event history: {path}")
    return problems


def event_record_maps(pid, ver):
    events = load_events(pid, ver)
    if not events:
        return None
    maps = {"ballots": {}, "blockers": {}, "resolutions": {}, "rounds": {}, "tallies": {}}

    def add(kind, path, sha):
        if isinstance(path, str) and isinstance(sha, str) and HEX_RE.fullmatch(sha):
            if path in maps[kind] and maps[kind][path] != sha:
                fail(4, f"conflicting event references for {path}")
            maps[kind][path] = sha

    for ev in events:
        t = ev["type"]
        p = ev.get("payload") or {}
        if t == "snapshot":
            for item in p.get("records") or []:
                if not isinstance(item, dict):
                    continue
                path = item.get("path")
                sha = item.get("sha256")
                if not isinstance(path, str) or not isinstance(sha, str):
                    continue
                hay = "/" + path.lstrip("/")
                if "/ballots/" in hay and path.endswith(".json"):
                    add("ballots", path, sha)
                elif "/blockers/" in hay and path.endswith(".resolve.json"):
                    add("resolutions", path, sha)
                elif "/blockers/" in hay and path.endswith(".json"):
                    add("blockers", path, sha)
                elif "/rounds/" in hay and path.endswith(".json"):
                    add("rounds", path, sha)
                elif "/tallies/" in hay and path.endswith(".json"):
                    add("tallies", path, sha)
        elif t == "open-vote":
            add("rounds", p.get("round_path"), p.get("round_sha256"))
        elif t == "ballot":
            add("ballots", p.get("ballot_path"), p.get("ballot_sha256"))
            add("blockers", p.get("blocker_path"), p.get("blocker_sha256"))
        elif t == "blocker-add":
            add("blockers", p.get("blocker_path"), p.get("blocker_sha256"))
        elif t == "blocker-resolve":
            add("resolutions", p.get("resolution_path"), p.get("resolution_sha256"))
        elif t == "tally":
            add("tallies", p.get("tally_path"), p.get("tally_sha256"))
    return maps


def load_meta(pid, ver):
    validate_id(pid)
    validate_version(ver)
    mp = meta_path(pid, ver)
    if not mp.is_file():
        fail(4, f"proposal metadata not found: {pid} {ver}")
    meta = read_json(mp)
    if not isinstance(meta, dict):
        fail(4, f"proposal metadata is not an object: {pid} {ver}")
    if meta.get("proposal_id") != pid or meta.get("version") != ver:
        fail(4, "proposal metadata does not match its filename")
    return meta


def require_schema2(meta):
    if meta.get("schema") != 2:
        fail(3, "legacy proposal (schema != 2); Batch A commands require schema 2", "INVALID_RECORD_SCHEMA")
    for key in ("proposal_id", "version", "title", "manifest_sha256", "manifest_file",
                "manifest_root", "proposal_sha256", "identity_assurance"):
        if not isinstance(meta.get(key), str):
            fail(4, f"proposal metadata field {key} must be a string")
    if not HEX_RE.fullmatch(meta["manifest_sha256"]) or not HEX_RE.fullmatch(meta["proposal_sha256"]):
        fail(4, "proposal metadata contains an invalid digest")
    if not isinstance(meta.get("allowed_roots"), list) or not all(isinstance(x, str) for x in meta["allowed_roots"]):
        fail(4, "proposal metadata allowed_roots must be a list of strings")


def verify_proposal(meta):
    pp = proposal_path(meta["proposal_id"], meta["version"])
    if not pp.is_file():
        fail(4, f"proposal file missing: {pp}")
    actual = sha256_file(pp)
    if actual != meta.get("proposal_sha256"):
        fail(4, f"proposal digest mismatch: expected {meta.get('proposal_sha256')}, got {actual}", "PROPOSAL_DIGEST_MISMATCH")


def under_roots(path, roots):
    for root in roots:
        try:
            if path == root or path.is_relative_to(root):
                return True
        except Exception:
            pass
    return False


def resolve_manifest_paths(manifest_file, manifest_root, allowed_roots):
    try:
        root = Path(manifest_root).resolve(strict=True)
    except FileNotFoundError:
        fail(4, f"manifest root not found: {manifest_root}", "BASELINE_INPUT_MISSING")
    if not root.is_dir():
        fail(4, "manifest_root is not a directory", "BASELINE_INPUT_MISSING")
    roots = [root]
    for raw in allowed_roots or []:
        try:
            p = Path(raw).resolve(strict=True)
        except FileNotFoundError:
            fail(4, f"allowed root not found: {raw}", "BASELINE_INPUT_MISSING")
        if not p.is_dir():
            fail(4, f"allowed root is not a directory: {raw}", "BASELINE_INPUT_MISSING")
        roots.append(p)
    if not manifest_file.exists():
        fail(4, f"manifest not found: {manifest_file}", "BASELINE_INPUT_MISSING")
    try:
        data = manifest_file.read_bytes()
    except OSError as e:
        fail(4, f"manifest is unreadable: {type(e).__name__}", "BASELINE_INPUT_CHANGED")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        fail(4, "manifest is not UTF-8 text", "BASELINE_INPUT_CHANGED")
    entries = []
    seen = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            fail(4, f"manifest line {lineno}: expected '<sha256>  <path>'", "BASELINE_INPUT_CHANGED")
        digest, raw_path = parts
        digest = digest.lower()
        if not HEX_RE.fullmatch(digest):
            fail(4, f"manifest line {lineno}: invalid sha256", "BASELINE_INPUT_CHANGED")
        if raw_path.startswith("*"):
            raw_path = raw_path[1:]
        if not raw_path or raw_path in seen:
            fail(4, f"manifest line {lineno}: empty or duplicate path", "BASELINE_INPUT_CHANGED")
        seen.add(raw_path)
        p = Path(raw_path)
        if ".." in p.parts:
            fail(4, f"manifest line {lineno}: parent traversal is not allowed: {raw_path}", "INVALID_IDENTIFIER")
        candidate = p if p.is_absolute() else root / p
        try:
            resolved = candidate.resolve(strict=True)
        except FileNotFoundError:
            fail(4, f"manifest input missing: {raw_path}", "BASELINE_INPUT_MISSING")
        if not resolved.is_file():
            fail(4, f"manifest input is not a regular file: {raw_path}", "BASELINE_INPUT_CHANGED")
        if not under_roots(resolved, roots):
            fail(4, f"manifest input outside allowed roots: {raw_path}", "INVALID_IDENTIFIER")
        if resolved == STATE_PATH.resolve() or resolved == LOCK_PATH.resolve():
            fail(4, f"manifest must not cover mutable council state/lock: {raw_path}", "INVALID_IDENTIFIER")
        actual = sha256_file(resolved)
        if actual != digest:
            fail(4, f"manifest formula mismatch: {raw_path} expected {digest}, got {actual}", "BASELINE_INPUT_CHANGED")
        entries.append({"path": raw_path, "resolved": str(resolved), "sha256": actual})
    if not entries:
        fail(4, "manifest has no entries", "BASELINE_INPUT_CHANGED")
    return entries, sha256_bytes(data)


def verify_manifest(meta):
    require_schema2(meta)
    mf = Path(meta["manifest_file"])
    if not mf.is_absolute():
        mf = ROOT / mf
    if not mf.is_file():
        fail(4, f"registered manifest file missing: {mf}", "BASELINE_INPUT_MISSING")
    try:
        data = mf.read_bytes()
    except OSError as e:
        fail(4, f"registered manifest is unreadable: {type(e).__name__}", "BASELINE_INPUT_CHANGED")
    if sha256_bytes(data) != meta.get("manifest_sha256"):
        fail(4, "registered manifest bytes changed", "BASELINE_INPUT_CHANGED")
    entries, manifest_digest = resolve_manifest_paths(mf, meta["manifest_root"], meta.get("allowed_roots") or [])
    if manifest_digest != meta.get("manifest_sha256"):
        fail(4, "manifest digest mismatch", "BASELINE_INPUT_CHANGED")
    return entries


def require_current(meta, state):
    if state.get("schema") != 2:
        fail(4, "governed Batch A operations require state schema 2")
    if state.get("active_proposal") != meta.get("proposal_id") or state.get("active_version") != meta.get("version"):
        fail(3, "not the current active proposal/version", "ACTIVE_PROPOSAL_CONFLICT")
    require_schema2(meta)
    if state.get("manifest_sha256") != meta.get("manifest_sha256"):
        fail(4, "state baseline digest does not match proposal metadata", "BASELINE_DIGEST_MISMATCH")


def verify_current(meta, state):
    require_current(meta, state)
    verify_proposal(meta)
    verify_manifest(meta)


def evidence_info(meta, raw_path):
    if not raw_path:
        fail(6, "evidence path is required", "EVIDENCE_MISMATCH")
    p = Path(raw_path)
    if not p.is_absolute():
        p = Path(meta["manifest_root"]) / p
    try:
        resolved = p.resolve(strict=True)
    except FileNotFoundError:
        fail(6, f"evidence file not found: {raw_path}", "EVIDENCE_MISMATCH")
    if not resolved.is_file():
        fail(6, f"evidence is not a regular file: {raw_path}", "EVIDENCE_MISMATCH")
    return {"path": str(resolved), "sha256": sha256_file(resolved)}


def cmd_register(a):
    validate_id(a.proposal_id)
    validate_version(a.version)
    if not a.title.strip():
        fail(3, "title is required")
    source = Path(a.file)
    if not source.is_file():
        fail(4, f"proposal file not found: {a.file}")
    try:
        manifest = Path(a.manifest).resolve(strict=True)
    except FileNotFoundError:
        fail(4, f"manifest not found: {a.manifest}")
    if not manifest.is_file():
        fail(3, "register requires --manifest")
    with mutation_lock():
        state = load_state()
        if state.get("schema") != 2:
            fail(3, "legacy schema 1 is read-only historical evidence; mutation refused", "INVALID_RECORD_SCHEMA")
        active = state.get("active_proposal")
        phase = state.get("phase")
        if active and phase not in ("idle", "frozen"):
            if active != a.proposal_id:
                fail(3, "another active deliberation exists; finish/freeze it before registering", "ACTIVE_PROPOSAL_CONFLICT")
            if phase == "voting":
                fail(3, "cannot register a revision while voting is open", "ACTIVE_PROPOSAL_CONFLICT")
            if phase not in ("question", "escalated"):
                fail(3, f"cannot register a revision while phase is {phase!r}; wait for question/escalated", "ACTIVE_PROPOSAL_CONFLICT")
        if active and active != a.proposal_id and phase == "frozen":
            active_ver = state.get("active_version")
            if active_ver and not load_events(active, active_ver):
                fail(3, "active legacy proposal has no event history; run council migrate --apply --authorize <reason> before registering another proposal",
                     "MIGRATION_REQUIRED")
        if proposal_path(a.proposal_id, a.version).exists() or meta_path(a.proposal_id, a.version).exists() or manifest_path(a.proposal_id, a.version).exists():
            fail(3, "version already exists; create a new version")
        existing_versions = versions_for_pid(a.proposal_id)
        new_num = version_number(a.version)
        if existing_versions:
            max_num = version_number(existing_versions[-1])
            if new_num != max_num + 1:
                fail(3, f"version must increment contiguously; next is v{max_num + 1}", "ACTIVE_PROPOSAL_CONFLICT")
            latest_existing = existing_versions[-1]
            problems = inspect_version_history(a.proposal_id, latest_existing)
            if problems:
                fail(4, "historical version integrity failure: " + "; ".join(
                    str(p.get("reason", p)) for p in problems[:4]), "STATE_INTEGRITY_FAILURE")
            preserved_failed = version_final_failed_rounds(a.proposal_id, latest_existing)
        elif new_num != 1:
            fail(3, "the first version of a proposal must be v1", "INVALID_IDENTIFIER")
        else:
            preserved_failed = 0
        history = []
        for prior_ver in existing_versions:
            prior_events = load_events(a.proposal_id, prior_ver)
            if not prior_events:
                fail(4, f"prior version has no event history: {prior_ver}", "STATE_INTEGRITY_FAILURE")
            history.append({
                "version": prior_ver,
                "last_event_seq": prior_events[-1]["seq"],
                "last_event_digest": prior_events[-1]["digest"],
            })
        try:
            manifest_root = Path(a.manifest_root).resolve(strict=True)
        except FileNotFoundError:
            fail(4, f"manifest root not found: {a.manifest_root}")
        if not manifest_root.is_dir():
            fail(3, "register requires an existing --manifest-root directory")
        allowed_roots = a.allow_root or []
        manifest_bytes = manifest.read_bytes()
        manifest_sha = sha256_bytes(manifest_bytes)
        entries, parsed_sha = resolve_manifest_paths(manifest, str(manifest_root), allowed_roots)
        if parsed_sha != manifest_sha:
            fail(4, "manifest digest changed while reading")
        proposal_bytes = source.read_bytes()
        proposal_sha = sha256_bytes(proposal_bytes)
        dest = proposal_path(a.proposal_id, a.version)
        mdst = manifest_path(a.proposal_id, a.version)
        meta = {
            "schema": 2,
            "proposal_id": a.proposal_id,
            "version": a.version,
            "title": a.title,
            "manifest_sha256": manifest_sha,
            "manifest_file": str(mdst.relative_to(ROOT)),
            "manifest_root": str(manifest_root),
            "allowed_roots": [str(Path(x).resolve(strict=True)) for x in allowed_roots],
            "manifest_entries": len(entries),
            "proposal_sha256": proposal_sha,
            "created_at": now_iso(),
            "identity_assurance": "declared",
            "open_blockers": [],
        }
        write_bytes(dest, proposal_bytes, exclusive=True)
        write_bytes(mdst, manifest_bytes, exclusive=True)
        write_json(meta_path(a.proposal_id, a.version), meta, exclusive=True)
        state = default_state()
        state.update({
            "schema": 2,
            "phase": "distribute",
            "active_proposal": a.proposal_id,
            "active_version": a.version,
            "manifest_sha256": manifest_sha,
            "round": 0,
            "failed_rounds": preserved_failed,
            "deadline_at": None,
            "last_tally": None,
            "last_tally_attempt": None,
            "changes_requested": False,
        })
        commit_event(state, a.proposal_id, a.version, "register", {
            "title": a.title,
            "proposal_sha256": proposal_sha,
            "manifest_sha256": manifest_sha,
            "manifest_entries": len(entries),
            "identity_assurance": "declared",
            "failed_rounds": preserved_failed,
            "history": history,
        })
    print(json.dumps(meta, ensure_ascii=False, indent=2))


def cmd_open_vote(a):
    validate_id(a.proposal_id)
    validate_version(a.version)
    deadline = parse_iso(a.deadline, "deadline")
    with mutation_lock():
        meta = load_meta(a.proposal_id, a.version)
        state = load_state()
        verify_current(meta, state)
        if state.get("phase") not in ("distribute", "question", "verify"):
            fail(3, f"cannot open voting from phase {state.get('phase')!r}")
        if state.get("phase") == "question" and state.get("changes_requested"):
            fail(3, "request_changes requires a revised proposal version before another vote")
        round_no = int(state.get("round") or 0) + 1
        if round_no > 3:
            fail(3, "maximum of three voting rounds reached")
        rr = round_record_path(a.proposal_id, a.version, round_no)
        if rr.exists():
            fail(3, f"round record already exists: {round_no}")
        write_json(rr, {
            "schema": 2,
            "proposal_id": a.proposal_id,
            "version": a.version,
            "round": round_no,
            "deadline_at": deadline.isoformat(),
            "proposal_sha256": meta.get("proposal_sha256"),
            "baseline_sha256": meta.get("manifest_sha256"),
            "created_at": now_iso(),
        }, exclusive=True)
        state.update({"phase": "voting", "round": round_no, "deadline_at": deadline.isoformat()})
        commit_event(state, a.proposal_id, a.version, "open-vote", {
            "round": round_no,
            "deadline_at": deadline.isoformat(),
            "round_path": rel_root(rr),
            "round_sha256": sha256_file(rr),
        }, bootstrap=True)
    print(json.dumps({
        "proposal_id": a.proposal_id,
        "version": a.version,
        "round": round_no,
        "deadline_at": deadline.isoformat(),
        "phase": "voting",
    }, ensure_ascii=False, indent=2))


def cmd_ballot(a):
    validate_id(a.proposal_id)
    validate_version(a.version)
    validate_seat(a.seat)
    validate_vote(a.vote)
    if a.identity_assurance != "declared":
        fail(6, "only declared identity assurance is implemented in Batch A")
    with mutation_lock():
        meta = load_meta(a.proposal_id, a.version)
        state = load_state()
        verify_current(meta, state)
        if state.get("phase") != "voting":
            fail(3, "ballots are only accepted in voting phase", "VOTING_CLOSED")
        round_no = int(state.get("round") or 0)
        if a.round != round_no:
            fail(3, f"round mismatch: expected {round_no}, got {a.round}", "WRONG_ROUND")
        deadline = parse_iso(state.get("deadline_at"), "deadline")
        if now_dt() >= deadline:
            fail(3, "voting deadline has passed", "DEADLINE_EXCEEDED")
        if a.proposal_sha256.lower() != meta["proposal_sha256"]:
            fail(4, "proposal digest mismatch", "PROPOSAL_DIGEST_MISMATCH")
        if a.baseline_sha256.lower() != meta["manifest_sha256"]:
            fail(4, "baseline digest mismatch", "BASELINE_DIGEST_MISMATCH")
        ev = evidence_info(meta, a.evidence)
        received = now_dt()
        if received >= deadline:
            fail(3, "voting deadline passed while recording ballot evidence", "DEADLINE_EXCEEDED")
        bp = ballot_path(a.proposal_id, a.version, round_no, a.seat)
        event_seen = any(
            ev.get("type") == "ballot"
            and (ev.get("payload") or {}).get("seat") == a.seat
            and (ev.get("payload") or {}).get("round") == round_no
            for ev in load_events(a.proposal_id, a.version)
        )
        refs = event_record_maps(a.proposal_id, a.version)
        snapshot_seen = bool(refs and rel_root(bp) in refs["ballots"])
        if bp.exists() or event_seen or snapshot_seen:
            fail(3, "duplicate ballot: this seat already voted for this version/round", "DUPLICATE_BALLOT")
        ballot = {
            "schema": 2,
            "proposal_id": a.proposal_id,
            "version": a.version,
            "round": round_no,
            "seat": a.seat,
            "vote": a.vote,
            "reason": a.reason or "",
            "proposal_sha256": meta["proposal_sha256"],
            "baseline_sha256": meta["manifest_sha256"],
            "identity_assurance": "declared",
            "evidence": ev["path"],
            "evidence_sha256": ev["sha256"],
            "received_at": received.isoformat(timespec="microseconds"),
        }
        ballot_bytes = json_bytes(ballot)
        ballot_sha = sha256_bytes(ballot_bytes)
        blocker_ref = None
        if a.vote == "block":
            bdir = blockers_dir(a.proposal_id, a.version)
            bid = next_blocker_id(bdir)
            blocker = {
                "schema": 2,
                "blocker_id": bid,
                "proposal_id": a.proposal_id,
                "version": a.version,
                "owner": a.seat,
                "condition": "Blocking ballot: " + (a.reason or "no reason given"),
                "opened_by": a.seat,
                "evidence": {"path": ev["path"], "sha256": ev["sha256"]},
                "source": {
                    "type": "ballot",
                    "seat": a.seat,
                    "ballot": str(bp),
                    "ballot_sha256": ballot_sha,
                },
                "created_at": now_iso(),
                "status": "open",
            }
            bpath = bdir / f"{bid}.json"
            write_json(bpath, blocker, exclusive=True)
            blocker_ref = {
                "blocker_id": bid,
                "blocker_path": rel_root(bpath),
                "blocker_sha256": sha256_file(bpath),
            }
        write_bytes(bp, ballot_bytes, exclusive=True)
        event_payload = {
            "seat": a.seat,
            "vote": a.vote,
            "round": round_no,
            "ballot_path": rel_root(bp),
            "ballot_sha256": ballot_sha,
        }
        if blocker_ref:
            event_payload.update(blocker_ref)
        commit_event(state, a.proposal_id, a.version, "ballot", event_payload, bootstrap=True)
    print(json.dumps(ballot, ensure_ascii=False, indent=2))


def next_blocker_id(bdir):
    bdir.mkdir(parents=True, exist_ok=True)
    max_n = 0
    for p in bdir.glob("B-*.json"):
        m = re.match(r"^B-([0-9]{4,})(?:\.resolve)?\.json$", p.name)
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"B-{max_n + 1:04d}"


def all_blockers(bdir):
    if not bdir.exists():
        return []
    rows = []
    for p in sorted(bdir.glob("B-*.json")):
        m = re.match(r"^B-([0-9]{4,})\.json$", p.name)
        if not m:
            continue
        try:
            row = read_json(p)
        except CouncilError:
            row = None
        rows.append((m.group(0), p, row))
    return rows


def cmd_blocker_add(a):
    validate_id(a.proposal_id)
    validate_version(a.version)
    validate_seat(a.owner)
    validate_seat(a.opened_by)
    if not a.condition.strip():
        fail(3, "blocker condition is required")
    with mutation_lock():
        meta = load_meta(a.proposal_id, a.version)
        state = load_state()
        verify_current(meta, state)
        if state.get("phase") in ("frozen", "escalated"):
            fail(3, "cannot add blockers to a frozen/escalated proposal")
        ev = evidence_info(meta, a.evidence) if a.evidence else None
        bdir = blockers_dir(a.proposal_id, a.version)
        bid = next_blocker_id(bdir)
        blocker = {
            "schema": 2,
            "blocker_id": bid,
            "proposal_id": a.proposal_id,
            "version": a.version,
            "owner": a.owner,
            "condition": a.condition,
            "opened_by": a.opened_by,
            "evidence": ev,
            "created_at": now_iso(),
            "status": "open",
        }
        bpath = bdir / f"{bid}.json"
        write_json(bpath, blocker, exclusive=True)
        commit_event(state, a.proposal_id, a.version, "blocker-add", {
            "blocker_id": bid,
            "blocker_path": rel_root(bpath),
            "blocker_sha256": sha256_file(bpath),
            "owner": a.owner,
            "condition": a.condition,
        }, bootstrap=True)
    print(json.dumps(blocker, ensure_ascii=False, indent=2))


def cmd_blocker_resolve(a):
    validate_id(a.proposal_id)
    validate_version(a.version)
    validate_seat(a.resolved_by)
    with mutation_lock():
        meta = load_meta(a.proposal_id, a.version)
        state = load_state()
        if state.get("schema") != 2:
            fail(3, "legacy schema 1 is read-only historical evidence; mutation refused", "INVALID_RECORD_SCHEMA")
        if state.get("active_proposal") != a.proposal_id:
            fail(3, "not the active proposal", "ACTIVE_PROPOSAL_CONFLICT")
        if state.get("phase") in ("frozen", "escalated"):
            fail(3, "cannot resolve blockers on a frozen/escalated proposal")
        is_current = a.version == state.get("active_version")
        if is_current:
            verify_current(meta, state)
        else:
            require_schema2(meta)
            if not load_events(a.proposal_id, a.version):
                fail(4, "old version has no event history; cannot resolve its blocker")
        bdir = blockers_dir(a.proposal_id, a.version)
        if not BLOCKER_RE.fullmatch(a.blocker_id):
            fail(3, "invalid blocker id", "INVALID_IDENTIFIER")
        original = bdir / f"{a.blocker_id}.json"
        resolution = bdir / f"{a.blocker_id}.resolve.json"
        if not original.is_file():
            fail(4, f"blocker not found: {a.blocker_id}")
        row = read_json(original)
        if (not isinstance(row, dict) or row.get("schema") != 2
                or row.get("blocker_id") != a.blocker_id
                or row.get("proposal_id") != a.proposal_id
                or row.get("version") != a.version
                or row.get("owner") not in SEATS):
            fail(4, f"blocker record is inconsistent: {a.blocker_id}")
        if resolution.exists():
            fail(3, f"blocker already resolved: {a.blocker_id}")
        ev = evidence_info(meta, a.evidence)
        record = {
            "schema": 2,
            "blocker_id": a.blocker_id,
            "proposal_id": a.proposal_id,
            "version": a.version,
            "resolved_by": a.resolved_by,
            "evidence": ev,
            "resolved_at": now_iso(),
            "status": "resolved",
        }
        write_json(resolution, record, exclusive=True)
        event_payload = {
            "blocker_id": a.blocker_id,
            "resolution_path": rel_root(resolution),
            "resolution_sha256": sha256_file(resolution),
            "resolved_by": a.resolved_by,
        }
        if is_current:
            commit_event(state, a.proposal_id, a.version, "blocker-resolve", event_payload, bootstrap=True)
        else:
            append_event(a.proposal_id, a.version, "blocker-resolve", event_payload)
    print(json.dumps(record, ensure_ascii=False, indent=2))


def next_tally_attempt(tdir):
    tdir.mkdir(parents=True, exist_ok=True)
    max_n = 0
    for p in tdir.glob("tally-*.json"):
        m = re.match(r"^tally-([0-9]+)\.json$", p.name)
        if m:
            max_n = max(max_n, int(m.group(1)))
    return max_n + 1


def inspect_blockers(meta, bdir):
    open_blockers = []
    invalid = []
    refs = event_record_maps(meta.get("proposal_id"), meta.get("version"))
    blocker_refs = refs["blockers"] if refs is not None else None
    resolution_refs = refs["resolutions"] if refs is not None else None
    for name, path, row in all_blockers(bdir):
        bid = name[:-5]
        if not isinstance(row, dict):
            invalid.append({"type": "blocker", "blocker_id": bid, "reason": "corrupt blocker record"})
            continue
        if (row.get("schema") != 2 or row.get("blocker_id") != bid
                or row.get("proposal_id") != meta.get("proposal_id")
                or row.get("version") != meta.get("version")
                or row.get("owner") not in SEATS):
            invalid.append({"type": "blocker", "blocker_id": bid, "reason": "blocker metadata mismatch"})
            continue
        if blocker_refs is not None:
            rel = rel_root(path)
            if rel not in blocker_refs:
                invalid.append({"type": "blocker", "blocker_id": bid, "reason": "blocker record not referenced by event history"})
                continue
            if blocker_refs[rel] != sha256_file(path):
                invalid.append({"type": "blocker", "blocker_id": bid, "reason": "blocker record changed after acceptance"})
                continue
        resolution_path = bdir / f"{bid}.resolve.json"
        if not resolution_path.exists():
            open_blockers.append({"blocker_id": bid, "owner": row.get("owner"), "condition": row.get("condition")})
            continue
        if resolution_refs is not None:
            rel = rel_root(resolution_path)
            if rel not in resolution_refs:
                invalid.append({"type": "blocker", "blocker_id": bid, "reason": "resolution record not referenced by event history"})
                continue
            if resolution_refs[rel] != sha256_file(resolution_path):
                invalid.append({"type": "blocker", "blocker_id": bid, "reason": "resolution record changed after acceptance"})
                continue
        try:
            res = read_json(resolution_path)
            if (not isinstance(res, dict) or res.get("schema") != 2
                    or res.get("blocker_id") != bid
                    or res.get("proposal_id") != meta.get("proposal_id")
                    or res.get("version") != meta.get("version")
                    or res.get("resolved_by") not in SEATS
                    or res.get("status") != "resolved"):
                invalid.append({"type": "blocker", "blocker_id": bid, "reason": "resolution metadata mismatch"})
                continue
            ev = res.get("evidence") or {}
            p = Path(ev.get("path", ""))
            if not p.is_file():
                invalid.append({"type": "blocker", "blocker_id": bid, "reason": "resolution evidence missing"})
                continue
            if sha256_file(p) != ev.get("sha256"):
                invalid.append({"type": "blocker", "blocker_id": bid, "reason": "resolution evidence changed"})
        except Exception:
            invalid.append({"type": "blocker", "blocker_id": bid, "reason": "corrupt resolution record"})
    if blocker_refs is not None:
        seen_ids = {x.get("blocker_id") for x in invalid if isinstance(x, dict)}
        for path in sorted(blocker_refs):
            if not (ROOT / path).is_file():
                name = Path(path).name
                bid = name[:-5] if name.startswith("B-") and name.endswith(".json") else Path(path).stem
                if bid not in seen_ids:
                    invalid.append({"type": "blocker", "blocker_id": bid, "reason": "event-referenced blocker missing"})
                    seen_ids.add(bid)
    if resolution_refs is not None:
        seen_ids = {x.get("blocker_id") for x in invalid if isinstance(x, dict)}
        for path in sorted(resolution_refs):
            if not (ROOT / path).is_file():
                name = Path(path).name
                bid = name[:-len(".resolve.json")] if name.endswith(".resolve.json") else Path(path).stem
                if bid not in seen_ids:
                    invalid.append({"type": "blocker", "blocker_id": bid, "reason": "event-referenced resolution missing"})
                    seen_ids.add(bid)
    return open_blockers, invalid


def inspect_prior_blockers(pid, current_ver):
    open_all = []
    invalid_all = []
    rdir = ROOT / "records" / pid
    if not rdir.exists():
        return open_all, invalid_all
    for vdir in sorted(rdir.iterdir()):
        if not vdir.is_dir():
            continue
        ver = vdir.name
        if ver == current_ver or not VER_RE.fullmatch(ver):
            continue
        ob, inv = inspect_blockers({"proposal_id": pid, "version": ver}, blockers_dir(pid, ver))
        for item in ob:
            item = dict(item)
            item["version"] = ver
            open_all.append(item)
        for item in inv:
            item = dict(item)
            item["version"] = ver
            invalid_all.append(item)
    return open_all, invalid_all


def inspect_version_history(pid, current_ver):
    problems = []
    current_idx = version_number(current_ver)
    if current_idx is None:
        return problems
    versions = set(versions_for_pid(pid))
    seals = {}
    processed = set()
    while True:
        pending = [v for v in versions if v not in processed]
        if not pending:
            break
        for ver in pending:
            processed.add(ver)
            for ev in load_events(pid, ver):
                if ev.get("type") != "register":
                    continue
                for item in (ev.get("payload") or {}).get("history") or []:
                    if (isinstance(item, dict) and isinstance(item.get("version"), str)
                            and VER_RE.fullmatch(item["version"])):
                        versions.add(item["version"])
                        existing = seals.get(item["version"])
                        if existing is not None and (
                                existing.get("last_event_seq") != item.get("last_event_seq")
                                or existing.get("last_event_digest") != item.get("last_event_digest")):
                            problems.append({"type": "history", "version": item["version"],
                                             "reason": "conflicting registration seals"})
                        else:
                            seals[item["version"]] = item
                    elif isinstance(item, dict):
                        problems.append({"type": "history", "version": item.get("version"),
                                         "reason": "registration seal has invalid version"})
                break
    for ver in sorted(versions, key=lambda v: version_number(v)):
        idx = version_number(ver)
        if ver == current_ver:
            continue
        if idx is None or idx >= current_idx:
            continue
        evs = load_events(pid, ver)
        if not evs:
            problems.append({"type": "history", "version": ver, "reason": "prior version has no event history"})
            continue
        seal = seals.get(ver)
        if seal is not None:
            seq = seal.get("last_event_seq")
            digest = seal.get("last_event_digest")
            if (type(seq) is not int or not isinstance(digest, str) or seq < 1
                    or len(evs) < seq or evs[seq - 1].get("digest") != digest):
                problems.append({"type": "history", "version": ver,
                                 "reason": "prior version event chain does not match registration seal"})
                continue
        for problem in audit_event_records(pid, ver, evs):
            problems.append({"type": "history", "version": ver, "reason": problem})
    return problems


def inspect_ballots(meta, state, round_no):
    deadline = parse_iso(state.get("deadline_at"), "deadline")
    refs = event_record_maps(meta["proposal_id"], meta["version"])
    ballot_refs = refs["ballots"] if refs is not None else None
    missing, invalid, votes, evaluated = [], [], {}, []
    for seat in SEATS:
        bp = ballot_path(meta["proposal_id"], meta["version"], round_no, seat)
        if not bp.is_file():
            missing.append(seat)
            continue
        try:
            b = read_json(bp)
            bsha = sha256_file(bp)
        except Exception:
            try:
                bsha = sha256_file(bp)
            except Exception:
                bsha = None
            invalid.append({"seat": seat, "reason": "corrupt ballot record", "ballot_sha256": bsha})
            continue
        if not isinstance(b, dict):
            invalid.append({"seat": seat, "reason": "ballot record is not an object", "ballot_sha256": bsha})
            continue
        reasons = []
        if ballot_refs is not None:
            rel = rel_root(bp)
            if rel not in ballot_refs:
                reasons.append("ballot record not referenced by event history")
            elif ballot_refs[rel] != bsha:
                reasons.append("ballot record changed after acceptance")
        if b.get("schema") != 2:
            reasons.append("ballot schema mismatch")
        if b.get("proposal_id") != meta.get("proposal_id") or b.get("version") != meta.get("version"):
            reasons.append("proposal identity mismatch")
        if b.get("seat") != seat:
            reasons.append("seat mismatch")
        if type(b.get("round")) is not int or b.get("round") != round_no:
            reasons.append("round mismatch")
        if b.get("proposal_sha256") != meta.get("proposal_sha256"):
            reasons.append("proposal digest mismatch")
        if b.get("baseline_sha256") != meta.get("manifest_sha256"):
            reasons.append("baseline digest mismatch")
        if b.get("identity_assurance") != meta.get("identity_assurance", "declared"):
            reasons.append("identity assurance mismatch")
        if b.get("vote") not in VOTES:
            reasons.append("unknown vote")
        try:
            received = parse_iso(b.get("received_at"), "received_at")
            if received >= deadline:
                reasons.append("late ballot")
        except CouncilError:
            reasons.append("invalid received_at")
        ev = b.get("evidence")
        try:
            if isinstance(ev, dict):
                ep = Path(ev.get("path", ""))
                expected = ev.get("sha256")
            else:
                ep = Path(ev or "")
                expected = b.get("evidence_sha256")
            if not ep.is_file() or sha256_file(ep) != expected:
                reasons.append("evidence missing or changed")
        except Exception:
            reasons.append("evidence missing or unreadable")
        if reasons:
            invalid.append({"seat": seat, "reason": "; ".join(reasons), "ballot_sha256": bsha})
            continue
        votes[seat] = b.get("vote")
        evaluated.append({"seat": seat, "vote": b.get("vote"), "ballot": str(bp), "ballot_sha256": bsha})
    return missing, invalid, votes, evaluated


def cmd_tally(a):
    validate_id(a.proposal_id)
    validate_version(a.version)
    if a.preview == a.finalize:
        fail(3, "exactly one of --preview or --finalize is required")
    mode = "finalize" if a.finalize else "preview"
    with mutation_lock():
        meta = load_meta(a.proposal_id, a.version)
        state = load_state()
        verify_current(meta, state)
        if state.get("phase") != "voting":
            fail(3, "tally is only valid in voting phase")
        round_no = int(state.get("round") or 0)
        deadline = state.get("deadline_at")
        missing, invalid, votes, evaluated = inspect_ballots(meta, state, round_no)
        open_blockers, blocker_invalid = inspect_blockers(meta, blockers_dir(a.proposal_id, a.version))
        prior_open, prior_invalid = inspect_prior_blockers(a.proposal_id, a.version)
        open_blockers.extend(prior_open)
        blocker_invalid.extend(prior_invalid)
        invalid.extend(blocker_invalid)
        invalid.extend(inspect_version_history(a.proposal_id, a.version))
        passed = (
            not missing
            and not invalid
            and not open_blockers
            and all(votes.get(s) in PASS_VOTES for s in SEATS)
        )
        if passed:
            reason_code = "APPROVED"
        elif missing:
            reason_code = "MISSING_SEAT"
        elif open_blockers:
            reason_code = "OPEN_BLOCKER"
        elif invalid:
            reason_code = "INVALID_RECORD"
        else:
            reason_code = "NON_AFFIRMATIVE_VOTE"
        tdir = tallies_dir(a.proposal_id, a.version)
        attempt = next_tally_attempt(tdir)
        result = {
            "schema": 2,
            "proposal_id": a.proposal_id,
            "version": a.version,
            "mode": mode,
            "attempt": attempt,
            "round": round_no,
            "reason_code": reason_code,
            "deadline_at": deadline,
            "proposal_sha256": meta.get("proposal_sha256"),
            "baseline_sha256": meta.get("manifest_sha256"),
            "identity_assurance": meta.get("identity_assurance", "declared"),
            "passed": passed,
            "missing": missing,
            "invalid": invalid,
            "open_blockers": open_blockers,
            "votes": votes,
            "evaluated_ballots": evaluated,
            "tallied_at": now_iso(),
        }
        tpath = tdir / f"tally-{attempt:04d}.json"
        write_json(tpath, result, exclusive=True)
        event_payload = {
            "mode": mode,
            "attempt": attempt,
            "round": round_no,
            "passed": passed,
            "tally_path": rel_root(tpath),
            "tally_sha256": sha256_file(tpath),
        }
        if mode == "finalize":
            current_failed = effective_failed_rounds(state, a.proposal_id, a.version)
            failed_after = current_failed + (0 if passed else 1)
            state["failed_rounds"] = failed_after
            if passed:
                state["phase"] = "frozen"
                state["changes_requested"] = False
            elif failed_after >= 3:
                state["phase"] = "escalated"
                state["changes_requested"] = round_has_request_changes(meta, round_no)
            else:
                state["phase"] = "question"
                state["changes_requested"] = round_has_request_changes(meta, round_no)
            state["last_tally"] = result
            state["last_tally_attempt"] = str(tpath.relative_to(ROOT))
            event_payload.update({
                "phase_after": state["phase"],
                "changes_requested_after": state["changes_requested"],
                "failed_rounds_after": failed_after,
                "last_tally_attempt": state["last_tally_attempt"],
                "last_tally": result,
            })
        commit_event(state, a.proposal_id, a.version, "tally", event_payload, bootstrap=True)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if passed else 2


def cmd_status(_a):
    state = load_state()
    out = {"schema": STATUS_SCHEMA, "tool": "council-status", "state": state}
    compat = {
        "state_schema": state.get("schema"),
        "mutations": "enabled" if state.get("schema") == 2 else "disabled",
    }
    if state.get("schema") == 1:
        compat.update({"reader": "legacy-schema-1", "event_history": False, "reconstructable": False})
    pid, ver = state.get("active_proposal"), state.get("active_version")
    if pid and ver:
        meta = load_meta(pid, ver)
        if state.get("schema") == 2 and meta.get("schema") != 2:
            fail(4, "active proposal metadata is not schema 2")
        if meta.get("schema") == 2:
            require_schema2(meta)
        out["proposal"] = meta
        if meta.get("schema") == 2:
            events = load_events(pid, ver)
            if events:
                compat.update({"reader": "event-backed-schema-2", "event_history": True, "reconstructable": True})
                out["events"] = {
                    "count": len(events),
                    "last_event_id": events[-1]["event_id"],
                    "last_event_seq": events[-1]["seq"],
                }
            else:
                compat.update({
                    "reader": "legacy-schema-2",
                    "event_history": False,
                    "reconstructable": False,
                    "migration": "required",
                })
        if meta.get("schema") == 2 and state.get("phase") == "voting":
            round_no = int(state.get("round") or 0)
            out["ballots"] = [
                {"seat": s, "submitted": ballot_path(pid, ver, round_no, s).is_file()}
                for s in SEATS
            ]
            open_blockers, invalid = inspect_blockers(meta, blockers_dir(pid, ver))
            out["blockers"] = {"open": open_blockers, "invalid": invalid}
    out["compatibility"] = compat
    print(json.dumps(out, ensure_ascii=False, indent=2))


def cmd_verify(a):
    state = load_state()
    pid = a.proposal_id or state.get("active_proposal")
    ver = a.version or state.get("active_version")
    if not pid or not ver:
        fail(3, "no active proposal to verify")
    meta = load_meta(pid, ver)
    require_schema2(meta)
    verify_proposal(meta)
    entries = verify_manifest(meta)
    result = {
        "proposal_id": pid,
        "version": ver,
        "proposal_sha256": meta.get("proposal_sha256"),
        "manifest_sha256": meta.get("manifest_sha256"),
        "manifest_entries": len(entries),
        "ok": True,
    }
    if state.get("active_proposal") == pid and state.get("active_version") == ver:
        result["active"] = True
        result["phase"] = state.get("phase")
    events = load_events(pid, ver)
    if events:
        reconstructed, events = replay_events(pid, ver)
        if (state.get("schema") == 2 and state.get("active_proposal") == pid
                and state.get("active_version") == ver
                and normalized_state_for_compare(reconstructed) != normalized_state_for_compare(state)):
            fail(4, "state.json does not match event history; run: council recover --dry-run")
        problems = audit_event_records(pid, ver, events)
        if problems:
            fail(4, "event history integrity failure: " + "; ".join(problems[:6]))
        result["events"] = {
            "count": len(events),
            "last_event_id": events[-1]["event_id"],
        }
        result["event_history_ok"] = True
    print(json.dumps(result, ensure_ascii=False, indent=2))


def read_state_lenient():
    if not STATE_PATH.exists():
        return None, None, "missing"
    try:
        raw = STATE_PATH.read_bytes()
    except OSError as e:
        return None, None, f"unreadable: {type(e).__name__}"
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, raw, "corrupt JSON"
    if not isinstance(obj, dict):
        return None, raw, "not an object"
    return obj, raw, None


def discover_event_candidates():
    root = ROOT / "records"
    if not root.exists():
        return []
    cands = set()
    for evdir in root.glob("*/*/events"):
        if evdir.is_dir() and any(evdir.glob("event-*.json")):
            cands.add((evdir.parent.parent.name, evdir.parent.name))
    return sorted(cands)


def has_record_artifacts():
    for sub in ("proposals", "ballots", "records"):
        d = ROOT / sub
        if d.exists() and any(d.iterdir()):
            return True
    return False


def recovery_report():
    report = {
        "schema": STATUS_SCHEMA,
        "tool": "council-recover",
        "recoverable": False,
        "action": "none",
        "details": [],
        "exit_code": 0,
    }
    state, raw, state_error = read_state_lenient()
    pid = ver = None
    if isinstance(state, dict):
        pid, ver = state.get("active_proposal"), state.get("active_version")
    if not (isinstance(pid, str) and isinstance(ver, str) and pid and ver):
        cands = discover_event_candidates()
        if len(cands) == 1:
            pid, ver = cands[0]
        elif len(cands) > 1:
            pids = {p for p, _ in cands}
            if len(pids) == 1:
                pid = cands[0][0]
                ordered = sorted((v for _, v in cands if version_number(v) is not None), key=version_number)
                ver = ordered[-1] if ordered else cands[0][1]
            else:
                report.update({
                    "recoverable": False,
                    "action": "ambiguous",
                    "exit_code": 4,
                    "details": ["multiple event histories exist: " + ", ".join(f"{p}/{v}" for p, v in cands)],
                })
                return report
        else:
            if state_error == "missing":
                if has_record_artifacts():
                    report.update({
                        "recoverable": False,
                        "action": "unrecoverable",
                        "exit_code": 4,
                        "details": ["state.json missing and no event history; orphan records present"],
                    })
                else:
                    report.update({
                        "recoverable": True,
                        "action": "none",
                        "current_state": "missing",
                        "reconstructed_state": default_state(),
                    })
                return report
            if state is None:
                report.update({
                    "recoverable": False,
                    "action": "unrecoverable",
                    "exit_code": 4,
                    "details": [f"state.json {state_error} and no event history"],
                })
                return report
            schema = state.get("schema")
            if schema == 1:
                report.update({
                    "recoverable": False,
                    "action": "legacy-schema-1-read-only",
                    "current_state": "legacy-schema-1",
                    "details": ["historical schema 1 is readable but not event-backed; no in-place recovery"],
                })
                return report
            if schema == 2:
                report.update({
                    "recoverable": False,
                    "action": "migration_required",
                    "current_state": "legacy-schema-2-no-events",
                    "details": ["run council migrate --apply --authorize <reason> to snapshot the current state"],
                })
                return report
            report.update({
                "recoverable": False,
                "action": "unrecoverable",
                "exit_code": 4,
                "details": [f"unsupported state schema: {schema!r}"],
            })
            return report
    if isinstance(pid, str) and pid:
        versions = versions_for_pid(pid)
        if versions:
            latest = versions[-1]
            if version_number(ver) is not None and version_number(latest) is not None \
                    and version_number(latest) > version_number(ver):
                report["superseded_from"] = ver
                report["details"].append(f"state/active version {ver} superseded by {latest}")
                ver = latest
    if isinstance(pid, str) and pid:
        try:
            others = open_proposals()
        except CouncilError as e:
            report.update({
                "recoverable": False,
                "action": "unrecoverable",
                "exit_code": 4,
                "details": [f"event history integrity failure: {e.message}"],
            })
            return report
        if len(others) > 1:
            report.update({
                "recoverable": False,
                "action": "ambiguous",
                "exit_code": 4,
                "details": ["multiple open proposals exist: " + ", ".join(
                    f"{o['proposal_id']}/{o['version']}" for o in others)],
            })
            return report
        if len(others) == 1:
            other = others[0]
            if other["proposal_id"] != pid or other["version"] != ver:
                report["superseded_from"] = f"{pid}/{ver}"
                report["details"].append(
                    f"state points at {pid}/{ver} while {other['proposal_id']}/{other['version']} is open ({other['phase']})")
                pid = other["proposal_id"]
                ver = other["version"]
    report["proposal_id"] = pid
    report["version"] = ver
    try:
        events = load_events(pid, ver)
    except CouncilError as e:
        report.update({
            "recoverable": False,
            "action": "unrecoverable",
            "exit_code": 4,
            "details": [f"event history integrity failure: {e.message}"],
        })
        return report
    if not events:
        schema = state.get("schema") if isinstance(state, dict) else None
        if schema == 1:
            report.update({
                "recoverable": False,
                "action": "legacy-schema-1-read-only",
                "current_state": "legacy-schema-1",
                "details": ["historical schema 1 has no event history"],
            })
            return report
        if schema == 2 and state_error is None and not any(k in state for k in EVENT_STATE_FIELDS):
            report.update({
                "recoverable": False,
                "action": "migration_required",
                "current_state": "legacy-schema-2-no-events",
                "details": ["schema-2 state has no event history; run council migrate --apply --authorize <reason>"],
            })
            return report
        report.update({
            "recoverable": False,
            "action": "unrecoverable",
            "exit_code": 4,
            "details": ["state references event history but no events exist"],
        })
        return report
    report["event_count"] = len(events)
    report["last_event_id"] = events[-1]["event_id"]
    report["last_event_seq"] = events[-1]["seq"]
    if (isinstance(state, dict) and state.get("active_proposal") == pid
            and state.get("active_version") == ver):
        state_seq = state.get("last_event_seq")
        if type(state_seq) is int and state_seq > events[-1]["seq"]:
            report.update({
                "recoverable": False,
                "action": "unrecoverable",
                "exit_code": 4,
                "details": [f"state references event seq {state_seq} but event history ends at {events[-1]['seq']}"],
            })
            return report
    try:
        reconstructed, events = replay_events(pid, ver)
    except CouncilError as e:
        report.update({
            "recoverable": False,
            "action": "unrecoverable",
            "exit_code": 4,
            "details": [f"event replay failed: {e.message}"],
        })
        return report
    problems = audit_event_records(pid, ver, events)
    if problems:
        report.update({
            "recoverable": False,
            "action": "unrecoverable",
            "exit_code": 4,
            "details": ["event record integrity failure: " + "; ".join(problems[:6])],
        })
        return report
    report["reconstructed_state"] = reconstructed
    if state_error == "missing":
        report.update({"recoverable": True, "action": "rewrite_state", "current_state": "missing"})
    elif state_error:
        report.update({
            "recoverable": True,
            "action": "rewrite_state",
            "current_state": "corrupt",
            "details": [f"state.json {state_error}"],
        })
    elif normalized_state_for_compare(state) == normalized_state_for_compare(reconstructed):
        report.update({"recoverable": True, "action": "none", "current_state": "matches_event_history"})
    else:
        differing = sorted(k for k in set(state) | set(reconstructed) if state.get(k) != reconstructed.get(k))
        report.update({
            "recoverable": True,
            "action": "rewrite_state",
            "current_state": "mismatch",
            "details": ["state fields differ from event history: " + ", ".join(differing[:10])],
        })
    return report


def cmd_recover(a):
    if a.dry_run == a.apply:
        fail(3, "exactly one of --dry-run or --apply is required")
    if a.apply and not (a.authorize or "").strip():
        fail(3, "--apply requires --authorize <reason>")
    if a.dry_run:
        report = recovery_report()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("exit_code", 0) == 0 else report.get("exit_code", 4)
    with mutation_lock():
        report = recovery_report()
        action = report.get("action")
        if action == "rewrite_state":
            state, raw, state_error = read_state_lenient()
            pid, ver = report["proposal_id"], report["version"]
            state_sha = sha256_bytes(raw) if raw is not None else None
            backup_rel = None
            if raw is not None:
                rdir = ROOT / "records" / pid / ver / "recovery"
                rdir.mkdir(parents=True, exist_ok=True)
                seq = report.get("event_count", 0)
                backup = rdir / f"state-before-{seq:06d}.json"
                n = 1
                while backup.exists():
                    backup = rdir / f"state-before-{seq:06d}-{n}.json"
                    n += 1
                write_bytes(backup, raw, exclusive=True)
                backup_rel = rel_root(backup)
            ev = append_event(pid, ver, "recover", {
                "authorization": a.authorize.strip(),
                "actor": "dsh",
                "previous_state_sha256": state_sha,
                "previous_state_backup": backup_rel,
                "previous_state": state_error or "valid",
                "reason": "state snapshot rewritten from event history",
            })
            reconstructed = copy.deepcopy(report["reconstructed_state"])
            reconstructed["last_event_seq"] = ev["seq"]
            reconstructed["last_event_id"] = ev["event_id"]
            reconstructed["last_event_sha256"] = ev["digest"]
            save_state(reconstructed, ev["at"])
            load_state()
            report.update({
                "applied": True,
                "authorization": a.authorize.strip(),
                "recovery_event_id": ev["event_id"],
                "backup": backup_rel,
                "state_after": reconstructed,
            })
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        if action == "migration_required":
            fail(3, "event history migration required; run council migrate --apply --authorize <reason>")
        if action == "legacy-schema-1-read-only":
            fail(3, "legacy schema 1 is read-only historical evidence; in-place recovery is not supported")
        if action == "none" and report.get("recoverable"):
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        fail(4, "recovery not possible: " + "; ".join(report.get("details") or [str(action)]))


def cmd_migrate(a):
    if a.dry_run == a.apply:
        fail(3, "exactly one of --dry-run or --apply is required")
    if a.apply and not (a.authorize or "").strip():
        fail(3, "--apply requires --authorize <reason>")
    state, raw, state_error = read_state_lenient()
    report = {"schema": STATUS_SCHEMA, "tool": "council-migrate", "action": "none", "details": []}
    if state_error:
        fail(4, f"state.json {state_error}; run council recover --dry-run")
    schema = state.get("schema")
    if schema == 1:
        report.update({
            "action": "legacy-schema-1-read-only",
            "compatibility": {"reader": "legacy-schema-1", "mutations": "disabled"},
        })
        if a.apply:
            fail(3, "legacy schema 1 is read-only historical evidence; migration in place is not supported")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if schema != 2:
        fail(4, f"unsupported state schema: {schema!r}")
    validate_state(state)
    validate_state_events(state)
    validate_state_consistency(state)
    pid, ver = state.get("active_proposal"), state.get("active_version")
    if not pid or not ver:
        report["details"] = ["no active proposal"]
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    report["proposal_id"] = pid
    report["version"] = ver
    try:
        events = load_events(pid, ver)
    except CouncilError as e:
        fail(4, f"event history integrity failure: {e.message}")
    if events:
        reconstructed, _ = replay_events(pid, ver)
        if normalized_state_for_compare(reconstructed) != normalized_state_for_compare(state):
            fail(4, "state.json does not match event history; run council recover --dry-run")
        report.update({"action": "none", "status": "event-backed", "event_count": len(events)})
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if any(k in state for k in EVENT_STATE_FIELDS):
        fail(4, "state references event history but no events exist; run council recover --dry-run")
    report.update({
        "action": "snapshot_needed",
        "details": ["create an initial snapshot event from the current schema-2 state"],
    })
    if a.dry_run:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    with mutation_lock():
        state, raw, state_error = read_state_lenient()
        if state_error or state.get("schema") != 2:
            fail(4, "state changed during migration")
        validate_state(state)
        validate_state_events(state)
        validate_state_consistency(state)
        if state.get("active_proposal") != pid or state.get("active_version") != ver:
            fail(4, "state changed during migration")
        ensure_state_failed_rounds(state)
        if load_events(pid, ver):
            fail(3, "event history appeared during migration")
        ev = append_event(pid, ver, "snapshot", {
            "state": state_without_event_fields(state),
            "records": record_inventory(pid, ver),
            "ballots": snapshot_ballot_entries(pid, ver),
            "provenance": "schema-2-snapshot-migration",
            "authorization": a.authorize.strip(),
        })
        state["last_event_seq"] = ev["seq"]
        state["last_event_id"] = ev["event_id"]
        state["last_event_sha256"] = ev["digest"]
        save_state(state, ev["at"])
        load_state()
        report.update({
            "applied": True,
            "event_id": ev["event_id"],
            "authorization": a.authorize.strip(),
        })
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0


class CouncilArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        print(json.dumps({
            "error": message,
            "exit_code": 3,
            "reason_code": "INVALID_REQUEST",
        }, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(3)


def build_parser():
    p = CouncilArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("register")
    r.add_argument("proposal_id")
    r.add_argument("version")
    r.add_argument("file")
    r.add_argument("--title", required=True)
    r.add_argument("--manifest", required=True)
    r.add_argument("--manifest-root", required=True)
    r.add_argument("--allow-root", action="append", default=[])
    r.set_defaults(func=cmd_register)

    ov = sub.add_parser("open-vote")
    ov.add_argument("proposal_id")
    ov.add_argument("version")
    ov.add_argument("--deadline", required=True)
    ov.set_defaults(func=cmd_open_vote)

    b = sub.add_parser("ballot")
    b.add_argument("proposal_id")
    b.add_argument("version")
    b.add_argument("seat")
    b.add_argument("vote")
    b.add_argument("--round", type=int, required=True)
    b.add_argument("--proposal-sha256", required=True)
    b.add_argument("--baseline-sha256", required=True)
    b.add_argument("--evidence", required=True)
    b.add_argument("--reason", default="")
    b.add_argument("--identity-assurance", default="declared")
    b.set_defaults(func=cmd_ballot)

    ba = sub.add_parser("blocker")
    bsub = ba.add_subparsers(dest="blocker_cmd", required=True)
    badd = bsub.add_parser("add")
    badd.add_argument("proposal_id")
    badd.add_argument("version")
    badd.add_argument("--owner", required=True)
    badd.add_argument("--condition", required=True)
    badd.add_argument("--evidence")
    badd.add_argument("--opened-by", default="dsh")
    badd.set_defaults(func=cmd_blocker_add)
    bres = bsub.add_parser("resolve")
    bres.add_argument("proposal_id")
    bres.add_argument("version")
    bres.add_argument("blocker_id")
    bres.add_argument("--resolved-by", required=True)
    bres.add_argument("--evidence", required=True)
    bres.set_defaults(func=cmd_blocker_resolve)

    t = sub.add_parser("tally")
    t.add_argument("proposal_id")
    t.add_argument("version")
    g = t.add_mutually_exclusive_group(required=True)
    g.add_argument("--preview", action="store_true")
    g.add_argument("--finalize", action="store_true")
    t.set_defaults(func=cmd_tally)

    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    v = sub.add_parser("verify")
    v.add_argument("proposal_id", nargs="?")
    v.add_argument("version", nargs="?")
    v.set_defaults(func=cmd_verify)

    mig = sub.add_parser("migrate")
    mg = mig.add_mutually_exclusive_group(required=True)
    mg.add_argument("--dry-run", action="store_true")
    mg.add_argument("--apply", action="store_true")
    mig.add_argument("--authorize", default="")
    mig.set_defaults(func=cmd_migrate)

    rec = sub.add_parser("recover")
    rg = rec.add_mutually_exclusive_group(required=True)
    rg.add_argument("--dry-run", action="store_true")
    rg.add_argument("--apply", action="store_true")
    rec.add_argument("--authorize", default="")
    rec.set_defaults(func=cmd_recover)

    return p


def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        rc = args.func(args)
    except CouncilError as e:
        print(json.dumps({"error": e.message, "exit_code": e.code, "reason_code": e.reason_code}, ensure_ascii=False), file=sys.stderr)
        sys.exit(e.code)
    sys.exit(rc or 0)


if __name__ == "__main__":
    main()
