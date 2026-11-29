"""Audit and supplement native reader slots exhausted by three received provider errors."""

import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from agent_memory_eval.analysis.recorded_decisions import RecordedDecisions, require
from agent_memory_eval.contracts.core import canonical, digest, new_id
from agent_memory_eval.contracts.validation import ROOT
from agent_memory_eval.experiments.batch_recovery import _restore_result, stage_lease
from agent_memory_eval.models.expense_ledger import read_run_reservations
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.reproduction.freeze import implementation_identity
from agent_memory_eval.study.five_form_episode import run_episode
from agent_memory_eval.study.lookup_episode import resolve_models
from agent_memory_eval.study.records import fixed, read
from pace_five_form_readers import PacedExpenses, paced_episode
from run_five_form_policy import PROTOCOL, STUDY, registration


SUPPLEMENT = "transient-supplement"
FORMAT = "agent-memory-five-form-transient-supplement/v1"


def checksum(path):
    return digest(path.read_bytes())


def smoke_task(reg):
    return min(reg["tasks"], key=lambda t: digest(canonical([STUDY, reg["benchmark"], "order", t])))


def audit(folder, reg, task, arm, n):
    path = folder / task / arm / f"attempt-{n}"
    marker = path.with_suffix(".json")
    row, assignment = read(path / "result.json"), read(marker)
    require(assignment == dict(phase="solve", status="started", task_id=task, arm=arm,
                               repetition=1, run_id=row["run_id"])
            and (row["task_id"], row["arm"], row["repetition"]) == (task, arm, 1), "Different reader assignment")
    rec = RecordedDecisions(path, row["run_id"], row["log_sha256"])
    start, = rec.of_type("run.started")
    end, = rec.of_type("run.ended")
    grade, = rec.of_type("outcome.scored")
    src, case = reg["sources"][task], reg["cases"][task]
    donors = reg["candidates"][task] if arm == "select" else [task]
    banks = [reg["banks"][d]["free" if arm == "select" else arm] for d in donors]
    control, = [e["payload"] for e in rec.of_type("business.transition")
                if e["payload"].get("origin") == "matched_trial.native_control"]
    receipt = rec.blobs.get(control["receipt_ref"])
    first = rec.requests[0]
    require(start["record_kind"] == "observed" and start["session_id"] == row["session_id"] != src["session_id"]
            and rec.start["fresh_session"] and rec.start["source_run_ids"] == [b["run_id"] for b in banks]
            and rec.items == [b["items"][0] for b in banks] and first["actor_role"] == "worker"
            and first["request_ref"]["sha256"] == row["first_worker_request_sha256"]
            and digest(canonical(rec.blobs.get(first["request_ref"]))) == row["first_worker_request_sha256"]
            and receipt == dict(registration_sha256=digest(canonical(reg)),
                                source_registration_sha256=reg["registration_sha256"],
                                native_sha256=case["native_sha256"], customer_opening_sha256=case["customer_opening_sha256"],
                                source_run_id=src["run_id"], source_log_sha256=src["log_sha256"])
            and control["control_ref"]["sha256"] == digest(canonical(rec.blobs.get(control["control_ref"]))) == case["native_sha256"]
            and end["payload"]["grading_status"] == grade["payload"]["grading_status"] == row["grading_status"]
            and (grade["payload"]["official_score"], grade["payload"]["official_success"]) ==
            (row["official_score"], row["official_success"])
            and (type(row["official_success"]) is bool) == (row["grading_status"] == "graded"),
            "Reader source, immutable memories, initial wire or native grading record changed")
    if row["grading_status"] == "graded":
        ref = grade["payload"]["official_artifact_ref"]
        require(ref and rec.blobs.get(ref) is not None, "Official score lacks a grade artifact")
    report = dict(attempt=n, run_id=row["run_id"], session_id=row["session_id"], log_sha256=row["log_sha256"],
                  result_sha256=checksum(path / "result.json"), marker_sha256=checksum(marker),
                  first_worker_request_sha256=row["first_worker_request_sha256"], official_success=row["official_success"])
    return row, rec, report


def failure(row, rec, allowed):
    require(row["official_success"] is None and row["official_score"] is None and row["status"] == "error"
            and row.get("error_code") in allowed, "Only an ungraded confirmed transient can enter recovery")
    end = rec.of_type("model.request_finished")[-1]
    last = end["payload"]
    req = rec.requests[-1]
    require(req["request_id"] == last["request_id"] and last["status"] == "error"
            and last["delivery_status"] == "response_received" and last.get("response_ref"),
            "No received provider error for the terminal request")
    error = rec.blobs.get(last["response_ref"])["error"]["code"]
    require(type(error) is int and row["error_code"] == f"HTTP_{error}", "Provider status differs from native error")
    wire = rec.blobs.get(req["request_ref"])
    return dict(error_code=row["error_code"], failed_at_utc=end["timestamp_utc"],
                actor_role=req["actor_role"], model=wire["model"], route=wire["provider"],
                failed_request_sha256=req["request_ref"]["sha256"], error_response_sha256=last["response_ref"]["sha256"])


def original(folder, reg, task, arm, allowed, ledger):
    evidence = []
    for n in (1, 2, 3):
        row, rec, record = audit(folder, reg, task, arm, n)
        reservations = ledger[row["run_id"]]
        require(len(reservations) == row["http_calls"] and [e["wire_sha256"] for e in reservations] ==
                [q["request_ref"]["sha256"] for q in rec.requests], "Submitted attempts differ from domain expense ledger")
        evidence.append(dict(record, **failure(row, rec, allowed)))
    require(len({e["first_worker_request_sha256"] for e in evidence}) == 1
            and len({e["session_id"] for e in evidence}) == len({e["run_id"] for e in evidence}) == 3,
            "Original attempts changed input or reused native identities")
    return evidence


def health(base, profile, since, *, proof=None):
    """Use a completed request initiated AFTER the last original error on this very role and route."""
    if proof is None:
        paths = sorted(base.glob("*/readers/*/*/attempt-*/result.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    else:
        require(proof["benchmark"] in {"retail", "airline"} and proof["task"].isdecimal()
                and proof["arm"] in {"fact", "episode", "procedure", "lesson", "free", "select"}
                and type(proof["attempt"]) is int and 1 <= proof["attempt"] <= 4, "Malformed recovery evidence path")
        paths = [base / proof["benchmark"] / "readers" / proof["task"] / proof["arm"]
                 / f"attempt-{proof['attempt']}" / "result.json"]
    for path in paths:
        domain, readers, task, arm, attempt, _ = path.relative_to(base).parts
        if domain not in ("retail", "airline") or readers != "readers":
            continue
        row = read(path)
        rec = RecordedDecisions(path.parent, row["run_id"], row["log_sha256"])
        for finish in reversed(rec.of_type("model.request_finished")):
            p = finish["payload"]
            start = rec.starts[p["request_id"]][0]
            q = start["payload"]
            role = q["actor_role"]
            if (role != since["actor_role"] or p["status"] != "response" or p["delivery_status"] != "response_received"
                    or datetime.fromisoformat(start["timestamp_utc"]) <= datetime.fromisoformat(since["failed_at_utc"])
                    or datetime.fromisoformat(finish["timestamp_utc"]) < datetime.fromisoformat(start["timestamp_utc"])
                    or proof is not None and p["request_id"] != proof["request_id"]):
                continue
            wire = rec.blobs.get(q["request_ref"])
            raw = rec.blobs.get(p["response_ref"])
            terms = profile["endpoint_terms"][role]
            if (wire["model"] != since["model"] or wire["provider"] != since["route"]
                    or raw.get("provider") != terms["provider_name"]
                    or raw.get("model") not in {terms["model"], profile["expected_revisions"][role]}
                    or not raw.get("choices") or raw["choices"][0]["message"].get("role") != "assistant"):
                continue
            result = dict(benchmark=domain, task=task, arm=arm, attempt=int(attempt.split("-")[1]),
                          run_id=row["run_id"], log_sha256=row["log_sha256"], actor_role=role, model=wire["model"],
                          provider=raw["provider"], request_id=q["request_id"], request_sha256=q["request_ref"]["sha256"],
                          response_sha256=p["response_ref"]["sha256"], requested_at_utc=start["timestamp_utc"],
                          received_at_utc=finish["timestamp_utc"])
            require(proof is None or result == proof, "Changed provider recovery proof")
            return result
    require(proof is None, "Sealed provider recovery receipt is no longer reproducible")
    return None


def certificate(workspace, folder, reg, spec, task, arm, originals, phase):
    side = folder / SUPPLEMENT / task / arm
    path = side / "registration.json"
    existing = read(path) if path.is_file() else None
    latest = {}
    for row in originals:
        role = row["actor_role"]
        if role not in latest or row["failed_at_utc"] > latest[role]["failed_at_utc"]:
            latest[role] = row
    profile = read(workspace / spec["model_profile"]["path"])
    require(checksum(workspace / spec["model_profile"]["path"]) == spec["model_profile"]["sha256"],
            "Changed project model profile")
    health_records = []
    for role in sorted(latest):
        saved = next(p for p in existing["provider_recovery"] if p["actor_role"] == role) if existing else None
        proof = health(folder.parent.parent, profile, latest[role], proof=saved)
        if proof is None:
            return None
        health_records.append(proof)
    preview = run_episode(workspace, reg, task, arm, None, None, dry_run=True)
    require(preview["http_calls"] == 0 and preview["first_worker_request_sha256"] ==
            originals[0]["first_worker_request_sha256"], "Supplement dry wire differs from the original native attempts")
    assignment = dict(phase="solve", status="started", task_id=task, arm=arm, repetition=1,
                      run_id=existing["assignment"]["run_id"] if existing else new_id("r"))
    cert = dict(format=FORMAT, study=STUDY, benchmark=reg["benchmark"], task=task, arm=arm,
                registration_sha256=digest(canonical(reg)), protocol_sha256=checksum(workspace / PROTOCOL),
                original_attempts=originals, provider_recovery=health_records, assignment=assignment,
                original_approval_sha256=checksum(workspace / "artifacts/approvals" / f"{STUDY}.json"),
                authorization="Current user instruction to retry provider outages. This supplement permits one identical "
                              "episode after three confirmed provider failures, within the existing reader ceiling.",
                code_sha256=checksum(Path(__file__)), pacing_sha256=checksum(Path(paced_episode.__code__.co_filename)),
                first_wire_preview=preview, max_usd=reg["max_usd"], native_implementation=reg["implementation"])
    if existing or phase != "inspect":
        side.mkdir(parents=True, exist_ok=True)
        fixed(path, cert)
    return cert


def fourth(workspace, folder, reg, task, arm, cert, models, judge, allowed):
    slot = folder / task / arm
    assignment = cert["assignment"]
    marker, path = slot / "attempt-4.json", slot / "attempt-4"
    fixed(marker, assignment)
    result_path = path / "result.json"
    if not result_path.exists():
        guard = PacedExpenses(folder, reg, models["user_simulator"]["id"])
        guard.run_id = assignment["run_id"]
        if (path / "log.jsonl").is_file():
            result = _restore_result(path, assignment)
            require(result.get("log_sha256"), "Reconcile the interrupted fourth episode; its reservation is retained")
        else:
            require(guard.run_id not in guard.ledger.reserved_runs, "Fourth submission has no recoverable native journal")
            guard.admission.before_episode()
            try:
                path.mkdir(exist_ok=True)
                result = guard.admission.run(lambda *_: paced_episode(
                    workspace, reg, task, arm, path, guard, models=models, judge_model=judge, run_id=guard.run_id), None, None)
            finally:
                guard.admission.close()
        fixed(result_path, result)
    row, rec, record = audit(folder, reg, task, arm, 4)
    require(row["run_id"] == assignment["run_id"] and row["first_worker_request_sha256"] ==
            cert["first_wire_preview"]["first_worker_request_sha256"] and
            all(row["session_id"] != a["session_id"] and row["run_id"] != a["run_id"] for a in cert["original_attempts"]),
            "Fourth episode differs from registered input or reuses a native identity")
    side = folder / SUPPLEMENT / task / arm
    ledger = read_run_reservations(folder / "expenses.jsonl")
    entries = ledger.get(row["run_id"], [])
    submitted = [q["request_ref"]["sha256"] for q in rec.requests
                 if rec.finishes[q["request_id"]]["delivery_status"] != "not_submitted"]
    require(len(entries) == row["http_calls"] and [e["wire_sha256"] for e in entries] == submitted,
            "Fourth native episode differs from its domain ledger")
    reported = sum((Decimal(e["cost"]) for e in entries if e["cost"] is not None), Decimal(0))
    held = sum((Decimal(e["reserved"]) for e in entries if e["cost"] is None), Decimal(0))
    complete = dict(certificate_sha256=checksum(side / "registration.json"), original_official_success=None,
                    fourth=record, error_code=row.get("error_code"), confirmed_transient=None,
                    spending=dict(requests=len(entries), reported_usd=str(reported), held_usd=str(held)))
    if row.get("error_code") in allowed and row["official_success"] is None:
        complete["confirmed_transient"] = failure(row, rec, allowed)
    fixed(side / "completion.json", complete)
    return row["official_success"]


def select_evidence(rec):
    listed = {}
    gets = {}
    operations = Counter()
    for event in rec.of_type("memory.returned"):
        p = event["payload"]
        operations[p["operation"] + "_" + p["status"]] += 1
        if p["status"] != "ok":
            continue
        if p["operation"] == "list":
            for item in p["items"]:
                listed.setdefault((item["item_id"], item["version_id"]), event["event_seq"])
        elif p["operation"] == "get":
            gets[event["event_id"]] = (event["event_seq"], p["items"])
    reached = []
    for q in rec.requests:
        if q["actor_role"] != "worker" or rec.finishes[q["request_id"]]["status"] != "response":
            continue
        if not any(s["field"] == "body" for s in rec.spans[q["request_id"]]):
            continue
        rec.visible(q, rec.blobs.get(q["request_ref"]))
        for s in rec.spans[q["request_id"]]:
            if s["field"] != "body":
                continue
            key = s["item_id"], s["version_id"]
            seq, items = gets[s["source"]["returned_event_id"]]
            require(any((item["item_id"], item["version_id"]) == key and "body" in item["fields"] for item in items),
                    "Selected item differs from actual memory return")
            reached.append(dict(item_id=key[0], version_id=key[1], request_sha256=q["request_ref"]["sha256"],
                                listed_before_get=key in listed and listed[key] < seq))
    return dict(returns=dict(operations), listed_items=len(listed), valid_gets=len(gets), body_in_answered_worker_input=bool(reached),
                first_reached=next(iter(reached), None))


def certify_smoke(folder, reg, allowed):
    task = smoke_task(reg)
    preview = {v["arm"]: v for v in read(folder / "first-wire-preflight.json")}
    require(set(preview) == set(reg["arm_orders"][task]) and preview["select"]["catalog"]["first_page_items"] == 3
            and preview["select"]["catalog"]["next_cursor"] is None and not preview["select"]["first_memory_fields"],
            "Incomplete six-arm first-wire or native catalog preview")
    counts, original_counts, sessions = Counter(), Counter(), set()
    arms = {}
    for arm in reg["arm_orders"][task]:
        slot = folder / task / arm
        paths = sorted(slot.glob("attempt-*.json"))
        require(paths and all(p.name == f"attempt-{i}.json" for i, p in enumerate(paths, 1)) and len(paths) <= 4,
                "Open or missing smoke assignment")
        n = len(paths)
        row, rec, record = audit(folder, reg, task, arm, n)
        before = row if n < 4 else audit(folder, reg, task, arm, 3)[0]
        current, prior = row["official_success"], before["official_success"]
        require(row["session_id"] not in sessions and preview[arm]["task_id"] == task and preview[arm]["http_calls"] == 0
                and preview[arm]["first_worker_request_sha256"] == record["first_worker_request_sha256"],
                "Smoke sessions or verified first wires differ")
        sessions.add(row["session_id"])
        if n == 4:
            side = folder / SUPPLEMENT / task / arm
            cert, completion = read(side / "registration.json"), read(side / "completion.json")
            require(cert["registration_sha256"] == digest(canonical(reg)) and cert["assignment"] == read(slot / "attempt-4.json")
                    and cert["original_attempts"] == original(folder, reg, task, arm, allowed, read_run_reservations(folder / "expenses.jsonl"))
                    and completion["certificate_sha256"] == checksum(side / "registration.json")
                    and completion["fourth"] == record, "Unverified smoke supplement")
        if current is None:
            require(n == 4 and completion["confirmed_transient"] == failure(row, rec, allowed),
                    "Smoke missingness is not an exhausted confirmed provider interruption")
        convert = {True: "success", False: "failure", None: "ungraded"}
        original_counts[convert[prior]] += 1
        counts[convert[current]] += 1
        arms[arm] = dict(record, original_official_success=prior)
        if arm == "select":
            arms[arm]["lookup"] = select_evidence(rec)
    require(any(a["official_success"] is not None for k, a in arms.items() if k != "select"),
            "No graded native automatic-delivery consultation in the smoke")
    result = dict(registration_sha256=digest(canonical(reg)), task=task, arms=arms,
                  original_counts=dict(original_counts), counts=dict(counts))
    # A genuine non-reading consultation stays in its assigned condition. The other
    # domain's smoke can independently show a complete native lookup when available.
    if not arms["select"]["lookup"]["body_in_answered_worker_input"]:
        other = {"retail": "airline", "airline": "retail"}[reg["benchmark"]]
        other_folder = folder.parent.parent / other / "readers"
        if (other_folder / "smoke.json").is_file():
            other_reg = read(other_folder / "registration.json")
            other_task = smoke_task(other_reg)
            pool = other_folder / other_task / "select"
            n = len(list(pool.glob("attempt-*.json")))
            _, other_log, other_record = audit(other_folder, other_reg, other_task, "select", n)
            result["other_domain_select_observation"] = dict(benchmark=other, task=other_task, **other_record,
                                                           lookup=select_evidence(other_log))
    side = folder / SUPPLEMENT
    side.mkdir(exist_ok=True)
    fixed(side / "smoke.json", result)
    # The frozen scheduler accepts the standard registration and observed counts.
    fixed(folder / "smoke.json", dict(registration_sha256=result["registration_sha256"], tasks=1, slots=len(arms),
                                      counts=dict(counts)))
    return result


def execute(workspace, domain, scope, phase):
    folder = workspace / "runs" / STUDY / domain / "readers"
    reg = read(folder / "registration.json")
    spec = registration(ROOT, workspace)
    require(reg["id"] == STUDY and reg["benchmark"] == domain and reg["max_usd"] == spec["benchmarks"][domain]["reader_max_usd"]
            and reg["approval"] == {k: spec[k] for k in ("retry_http", "retry_cooldown_seconds", "max_attempts_per_slot")}
            and reg["approval"]["max_attempts_per_slot"] == 3, "Changed reader registration, retries or stage budget")
    for ref in reg["relevance_seals"].values():
        asset_bytes(workspace, ref)
    allowed = {f"HTTP_{code}" for code in spec["retry_http"]}
    if phase == "certify-smoke":
        return certify_smoke(folder, reg, allowed)
    tasks = [smoke_task(reg)] if scope == "smoke" else reg["tasks"]
    ledger = read_run_reservations(folder / "expenses.jsonl")
    result, models = {}, None
    original_counts, supplemented = Counter(), Counter()
    for task in tasks:
        for arm in reg["arm_orders"][task]:
            slot = folder / task / arm
            last = slot / "attempt-3/result.json"
            if not last.is_file():
                continue
            row = read(last)
            if row["official_success"] is not None or row.get("error_code") not in allowed:
                continue
            side = folder / SUPPLEMENT / task / arm / "registration.json"
            require(not any(slot.glob("attempt-4*")) or side.is_file(), "Unregistered fourth attempt")
            names = {f"attempt-{n}{suffix}" for n in (1, 2, 3, 4) for suffix in ("", ".json")}
            require(all(p.name in names for p in slot.glob("attempt-*")), "Unexpected additional attempt")
            originals = original(folder, reg, task, arm, allowed, ledger)
            original_counts["ungraded"] += 1
            cert = certificate(workspace, folder, reg, spec, task, arm, originals, phase)
            key = task + "/" + arm
            if cert is None:
                result[key] = "awaiting_confirmed_role_recovery"
            elif phase == "run":
                if models is None:
                    require(implementation_identity(ROOT) == reg["implementation"], "Dispatch needs the frozen native runtime")
                    models, judge = resolve_models(workspace, reg)
                result[key] = fourth(workspace, folder, reg, task, arm, cert, models, judge, allowed)
                supplemented[{True: "success", False: "failure", None: "ungraded"}[result[key]]] += 1
            else:
                result[key] = dict(status="registered" if side.is_file() else "eligible", errors=originals,
                                   recovery=cert["provider_recovery"])
    return dict(scope=scope, eligible_original_outcomes=dict(original_counts), supplemental_outcomes=dict(supplemented),
                slots=result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("benchmark", choices=["retail", "airline"])
    parser.add_argument("phase", choices=["inspect", "register", "run", "certify-smoke"], default="inspect", nargs="?")
    parser.add_argument("--scope", choices=["smoke", "all"], default="smoke")
    parser.add_argument("--workspace", type=Path, required=True)
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    if args.phase == "inspect":
        print(execute(workspace, args.benchmark, args.scope, args.phase), flush=True)
    else:
        with stage_lease(workspace / "runs" / STUDY / args.benchmark / "readers"):
            print(execute(workspace, args.benchmark, args.scope, args.phase), flush=True)
