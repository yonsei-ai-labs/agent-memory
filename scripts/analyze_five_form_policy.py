"""Reproduce official five-form reader outcomes, paired effort and observed memory selection."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
from datetime import datetime
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import re
from statistics import mean, median
from tempfile import TemporaryDirectory

from agent_memory_eval.analysis.efficiency import END_SIGNALS, _public_effort, episode_effort, first_decision_effort
from agent_memory_eval.analysis.recorded_decisions import RecordedDecisions, require
from agent_memory_eval.analysis.selection import worker_choices
from agent_memory_eval.contracts.core import MemoryPolicy, canonical, digest, read_json
from agent_memory_eval.contracts.validation import ROOT
from agent_memory_eval.models.expense_ledger import read_run_reservations
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.recording.batch import usage_from_events
from agent_memory_eval.recording.journal import safe_path
from agent_memory_eval.study.cohort import pool_sources
from agent_memory_eval.study.cohort_evidence import item_exposure
from agent_memory_eval.study.five_form_episode import _first_wire
from agent_memory_eval.study.records import read, sealed_rows
from agent_memory_eval.study.transfer import decision_evidence
from agent_memory_eval.study.writer_stage import writer_sources


STUDY = "retail-airline-five-forms-01"
ROLES = ("worker", "user_simulator")
DETAILS = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens")
ARCHIVED_METRICS = ("customer_turns", "business_calls", "requests", "tokens", "usd",
                    *(f"{role}_{metric}" for role in ROLES for metric in DETAILS))
METRICS = (*ARCHIVED_METRICS, "first_worker_input_tokens", "first_worker_cached_input_tokens", "worker_requests")
TRANSITIONS = ("success_to_success", "success_to_failure", "failure_to_success", "failure_to_failure")
FLAGS = ("list_requested", "list_titles_returned", "list_titles_in_worker_input", "get_requested",
         "first_valid_get", "body_returned", "body_in_worker_input", "get_body_in_worker_input", "body_before_decision",
         "body_before_registered_action", "body_on_first_worker_input")
ITEM_TRACE = ("list_title_returned", "list_title_in_worker_input", "title_in_worker_input", "first_list_title_worker_step", "get_requested",
              "first_get_rank", "body_returned", "body_in_worker_input", "first_body_worker_step",
              "body_before_decision", "first_valid_selected")
CHOICE_RESULT = ("chosen_task", "chosen_item_id", "chosen_source_success", "chosen_label", "chose_own", "selection_status",
                 "complied_with_valid_read", "first_valid_get_step", "first_body_input_step", "decision_step")


def _csv(data):
    return csv.DictReader(StringIO(data.decode("utf-8")))


def _transition(earlier, later):
    if earlier is None or later is None:
        return "missing"
    return ("success" if earlier else "failure") + "_to_" + ("success" if later else "failure")


def _subtract(later, earlier):
    return later - earlier if later is not None and earlier is not None else None


def _compliance(valid_get, exposed_body):
    if valid_get is False or exposed_body is False:
        return False
    return True if valid_get is True and exposed_body is True else None


def _number(value):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        return Decimal(value)


def _official_breakdown(rec, grade):
    ref = grade.get("official_artifact_ref")
    if grade["grading_status"] != "graded" or not ref:
        return None
    report = rec.blobs.get(ref)
    reward = report.get("reward_info") or {}
    return dict(artifact_sha256=ref["sha256"], basis=reward.get("reward_basis"),
                breakdown=reward.get("reward_breakdown"), db_match=(reward.get("db_check") or {}).get("db_match"))


def _source_tool_vocabulary(rec, grade, domain):
    ref = grade.get("official_artifact_ref")
    messages = rec.blobs.get(ref).get("messages") if ref else None
    if messages is None:
        return None
    calls = [call for msg in messages if msg["role"] == "assistant" for call in msg.get("tool_calls") or []
             if call.get("requestor", "assistant") == "assistant" and not call["name"].startswith("memory_")]
    key = {"retail": "order_id", "airline": "reservation_id"}[domain]
    ids = set()
    for call in calls:
        args = call.get("arguments")
        value = args.get(key) if isinstance(args, dict) else None
        if isinstance(value, str) and value.removeprefix("#"):
            ids.add(value.removeprefix("#"))
    return dict(tool={c["name"] for c in calls}, identifier=ids)


def _body_vocabulary(body, source):
    # Count distinct exact strings with token boundaries. Repeating a past ID in a note
    # measures copying a value used in the source, regardless of whether that value was correct.
    result = {}
    for kind in ("tool", "identifier"):
        terms = source[kind] if source is not None else None
        result["source_distinct_" + kind + "s"] = len(terms) if terms is not None else None
        result["auto_body_distinct_source_" + kind + "_mentions"] = None if terms is None else sum(
            re.search(r"(?<![A-Za-z0-9_])" + re.escape(term) + r"(?![A-Za-z0-9_])", body) is not None for term in terms)
    return result


def _first_worker_usage(recording, first_sha256):
    requests = [q for q in recording.requests if q["actor_role"] == "worker"]
    if not requests:
        require(not first_sha256, "First-worker digest without a prepared worker request")
        return dict(first_worker_input_tokens=None, first_worker_cached_input_tokens=None, worker_requests=0)
    require(requests[0]["request_ref"]["sha256"] == first_sha256, "Tagged first-worker usage belongs to a different wire")
    finishes = [recording.finishes[q["request_id"]] for q in requests]
    usage = finishes[0].get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    prompt = usage.get("prompt_tokens")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    return dict(first_worker_input_tokens=prompt if type(prompt) is int and prompt >= 0 else None,
                first_worker_cached_input_tokens=cached if type(cached) is int and cached >= 0 else None,
                worker_requests=sum(v["delivery_status"] != "not_submitted" for v in finishes))


def _sources(workspace, spec, domain, old, review):
    part = spec["benchmarks"][domain]
    plan = read_json(asset_bytes(workspace, part["plan"]))
    registered, effective, _ = writer_sources(plan, workspace, workspace, spec["first_pass_release"])
    require(registered == read_json(asset_bytes(workspace, part["source_registration"])),
            "First-pass registration differs from the released source")
    cases = {c["task_id"]: c for c in registered["preflight"]["cases"] if c["scheduled_stages"] == ["source", "write"]}
    rules = {p["target"]: p["decision"] for p in plan["transfer"]["pairs"]}
    sources = {}
    for task in plan["benchmark"]["tasks"]:
        binding = effective[cases[task]["task"]]
        src = safe_path(workspace, binding["folder"])
        _, _, (allocation,) = sealed_rows(src, binding["seal"])
        result = allocation["result"]
        row, released = old[domain, task], review[domain, task]
        require(result["run_id"] == released["final_run"] == row["first_pass_run"] == binding["run_id"]
                and row["first_pass_success"] == str(binding["success"])
                and result["official_success"] is binding["success"]
                and result["grading_status"] == "graded" and released["source_seal_sha256"] == binding["seal"]
                and released["public_writer_context_sha256"] == binding["public_context_sha256"],
                "Archived first-pass metrics belong to a different final attempt")
        metrics = {k: _number(row["first_pass_" + k]) for k in ARCHIVED_METRICS}
        source_journal = safe_path(src, allocation["directory"])
        rec = RecordedDecisions(source_journal, result["run_id"], result["log_sha256"])
        grade, = rec.of_type("outcome.scored")
        metrics.update(_first_worker_usage(rec, result["first_worker_request_sha256"]))
        require(all(metrics[k] == _number(released[name]) for k, name in (
            ("requests", "requests_from_first_worker"), ("tokens", "tokens_from_first_worker"),
            ("customer_turns", "customer_turns"), ("business_calls", "agent_business_calls"))),
            "The two published sources disagree on final first-pass effort")
        sources[task] = dict(run_id=binding["run_id"], success=binding["success"], seal=binding["seal"],
                             log_sha256=result["log_sha256"], first_worker_request_sha256=result["first_worker_request_sha256"],
                             journal=str((src / allocation["directory"]).relative_to(workspace)), session_id=result["session_id"],
                             recovered=binding["folder"] != f"runs/{plan['id']}/task-{cases[task]['task']}/source",
                             first_registered_tool=released["first_registered_tool"] or None,
                             official_grade=_official_breakdown(rec, grade["payload"]),
                             vocabulary=_source_tool_vocabulary(rec, grade["payload"], domain),
                             recorded_usd=sum((Decimal(v["reported_usd"]) for v in result["billing_by_role"].values()), Decimal(0)),
                             **metrics)
    require(len(sources) == part["count"] and set(sources) == cases.keys() == rules.keys(), "Incomplete native source cohort")
    return sources, rules, {task: pool_sources(plan, task) for task in sources}


def _attempts(folder, task, arm):
    slot = folder / task / arm
    markers = sorted(slot.glob("attempt-*.json"), key=lambda p: int(p.stem.split("-")[1]))
    require(all(p.name == f"attempt-{n}.json" for n, p in enumerate(markers, 1)), "Missing reader attempt marker")
    require(all(p.with_suffix(".json").is_file() for p in slot.glob("attempt-*") if p.is_dir()),
            "Reader journal has no matching assignment marker")
    return [(p.with_suffix(""), (p.with_suffix("") / "result.json").is_file()) for p in markers]


def _decision(choices, rule, normal_end):
    steps = []
    for step in choices:
        if step["status"] != "response":
            continue
        message = step["response"]
        calls = message.get("tool_calls") or []
        actions = []
        for call in calls:
            fn = call["function"]
            if fn["name"] not in rule.get("tools", ()):
                continue
            try:
                args = read_json(fn["arguments"].encode())
            except (ValueError, UnicodeError):
                args = None
            actions.append(dict(name=fn["name"], arguments=args if isinstance(args, dict) else {},
                                arguments_valid=isinstance(args, dict)))
        fields = {v["field"] for v in step["visible_memory"]}
        public = (any(not c["function"]["name"].startswith("memory_") for c in calls)
                  or not calls and bool((message.get("content") or "").strip()))
        steps.append(dict(request=step["request_id"], title="title" in fields, body="body" in fields,
                          calls=actions, public_response=public))
    decision = decision_evidence(rule, steps, completed=normal_end)
    return decision["request"], (decision.get("call") or {}).get("name"), decision["correct"]


def _position(step, index, business):
    customers = sum(p["role"] == "user" and bool((p.get("text") or "").strip())
                    and p["text"].strip() not in END_SIGNALS for p in step["public_inputs"])
    return dict(step=index, request=step["request_id"], request_sha256=step["request_ref"]["sha256"],
                customer_inputs=customers, prior_business_calls=business)


def _opportunities(labels):
    known = sum(v == "relevant" for v in labels)
    unknown = sum(v in {None, "indeterminate"} for v in labels)
    require(len(labels) == 3 and all(v in {None, "relevant", "unrelated", "indeterminate"} for v in labels),
            "Unexpected candidate count or relevance judgment")
    return dict(relevant_candidates=known, indeterminate_candidates=unknown,
                opportunity="known_relevant" if known else "indeterminate" if unknown else "none_relevant",
                chance_lower=known / 3, chance_upper=(known + unknown) / 3,
                chance=known / 3 if unknown == 0 else None)


def _trace(rec, choices, sources, banks, rule, normal_end, graded):
    cutoff, operation, correct = _decision(choices, rule, normal_end)
    indexed = [dict(source=src, item_id=b["items"][0]["id"], version_id=b["items"][0]["version"]) for src, b in zip(sources, banks)]
    evidence = item_exposure(indexed, choices, rec.events.values(), cutoff, contents=rec.items, blobs=rec.blobs)
    items = {e["item_id"]: e for e in evidence}
    counts = Counter()
    positions, list_seen, body_seen, first_get = {}, {}, {}, None
    title_seen = set()
    returned_get_events, get_body_seen = set(), set()
    business, first_business = 0, None
    known_prefix = True
    first_known = None
    full = bool(choices) and (graded or normal_end)
    for i, step in enumerate(choices, 1):
        if step["status"] != "response":
            if step["delivery"] != "not_submitted":
                known_prefix = full = False
            continue
        pos = _position(step, i, business)
        if step["request_id"] == cutoff:
            positions["decision"] = pos
        for field in step["visible_memory"]:
            item, prop, via = field["item_id"], field["field"], field["via"]
            require(item in items, "Worker received an unregistered item")
            if prop == "title":
                title_seen.add(item)
                if via == "list":
                    list_seen.setdefault(item, i)
                    positions.setdefault("first_list_title_input", pos)
            if prop == "body":
                body_seen.setdefault(item, i)
                positions.setdefault("first_body_input", pos)
                if via == "get":
                    require(field["producer_event"] in returned_get_events,
                            "Body reached a worker without a verified successful get in an earlier response")
                    get_body_seen.add(item)
        for read_op in step["reads"]:
            name = read_op["name"]
            ret = read_op["returned"]
            counts[name] += 1
            if name == "memory_list":
                positions.setdefault("first_list", pos)
                if ret and ret["status"] == "ok" and ret["items"]:
                    counts["lists_returning_titles"] += 1
                if not ret or ret["status"] != "ok":
                    counts["list_error_or_unreturned"] += 1
                continue
            item = read_op["requested_item_id"]
            if item not in items:
                counts["unknown_or_invalid_get_id"] += 1
            if ret is None:
                counts["get_unreturned"] += 1
                continue
            if ret["status"] != "ok":
                counts["get_error"] += 1
                continue
            item_result, = ret["items"]
            require(item in items and item_result["item_id"] == item and item_result["version_id"] == items[item]["version_id"]
                    and "body" in item_result["fields"], "Successful get returned a different item or omitted its body")
            counts["valid_gets"] += 1
            returned_get_events.add(ret["event"])
            if first_get is None:
                first_get, first_known = item, known_prefix
                call = step["response"]["tool_calls"][read_op["call_index"]]
                positions["first_valid_get"] = dict(pos, call_id=call["id"], return_event=ret["event"],
                                                     response_sha256=step["response_ref"]["sha256"])
        step_business = [c["function"]["name"] for c in (step["response"].get("tool_calls") or [])
                         if not c["function"]["name"].startswith("memory_")]
        if step_business and first_business is None:
            first_business = step_business[0]
            positions["first_business"] = pos
        business += len(step_business)
    before = None if not cutoff else any("body" in v["before_decision_fields"] for v in evidence)
    body_stage = positions.get("first_body_input", {}).get("step")
    def observed(condition):
        return True if condition else False if full else None
    fields = dict(trace_complete=full, worker_steps=len(choices), first_business_call=first_business,
                  decision_basis="first_public_worker_response" if rule["kind"] == "official_only" else "first_matching_tool",
                  decision_call=operation, decision_correct=correct, list_requested=observed(counts["memory_list"]),
                  list_titles_returned=observed(counts["lists_returning_titles"]), list_titles_in_worker_input=observed(list_seen),
                  get_requested=observed(counts["memory_get"]), first_valid_get=observed(first_get),
                  body_returned=observed(counts["valid_gets"]), body_in_worker_input=observed(body_seen),
                  get_body_in_worker_input=observed(get_body_seen),
                  body_on_first_worker_input=body_stage == 1 if choices and choices[0]["status"] == "response" else None,
                  body_before_decision=before, body_before_registered_action=before if rule["kind"] == "first_matching_tool" else None,
                  first_valid_observed_item=first_get, first_valid_prefix_verified=first_known,
                  **{k: counts[k] for k in ("memory_list", "memory_get", "valid_gets", "unknown_or_invalid_get_id",
                                            "list_error_or_unreturned", "get_error", "get_unreturned")})
    for key, pos in positions.items():
        fields.update({key + "_" + k: v for k, v in pos.items()})
    per_item = {}
    for item, e in items.items():
        before_fields = e["before_decision_fields"]
        per_item[e["source"]] = dict(list_title_returned=observed("list" in e["returned_by"]),
            list_title_in_worker_input=observed(item in list_seen), title_in_worker_input=observed(item in title_seen),
            first_list_title_worker_step=list_seen.get(item),
            get_requested=observed(e["get_requested"]), first_get_rank=e["first_get_rank"],
            body_returned=observed("get" in e["returned_by"] and "body" in e["returned_fields"]),
            body_in_worker_input=observed(item in body_seen), first_body_worker_step=body_seen.get(item),
            body_before_decision="body" in before_fields if before_fields is not None else None,
            first_valid_selected=(item == first_get if first_get and first_known else False if full else None))
    return fields, per_item


def _expenses(entries):
    return dict(reported_usd=sum((Decimal(x["cost"]) for x in entries if x["cost"] is not None), Decimal(0)),
                held_usd=sum((Decimal(x["reserved"]) for x in entries if x["cost"] is None), Decimal(0)),
                http_calls=len(entries), unsettled_requests=sum(x["cost"] is None for x in entries))


def _terminal_failure(recording, row):
    event = recording.of_type("model.request_finished")[-1]
    end, req = event["payload"], recording.requests[-1]
    require(req["request_id"] == end["request_id"] and end["status"] == "error"
            and end["delivery_status"] == "response_received" and end["response_ref"], "No terminal provider response")
    code = recording.blobs.get(end["response_ref"]).get("error", {}).get("code")
    wire = recording.blobs.get(req["request_ref"])
    require(type(code) is int and row["error_code"] == f"HTTP_{code}", "Terminal provider response disagrees with the native error")
    return dict(error_code=row["error_code"], failed_at_utc=event["timestamp_utc"], actor_role=req["actor_role"],
                model=wire["model"], route=wire["provider"], failed_request_sha256=req["request_ref"]["sha256"],
                error_response_sha256=end["response_ref"]["sha256"])


def _reconciled(path, info, row, folder, allowed):
    closure = read(path)
    expected = dict(attempt=4, result_sha256=info["supplement_result_sha256"],
                    marker_sha256=digest(folder.with_suffix(".json").read_bytes()),
                    **{k: row[k] for k in ("run_id", "session_id", "log_sha256", "first_worker_request_sha256", "official_success")})
    failure = None
    if row.get("error_code") in allowed and row["official_success"] is None:
        failure = _terminal_failure(RecordedDecisions(folder, row["run_id"], row["log_sha256"]), row)
    spending = dict(requests=info["http_calls"], reported_usd=str(info["reported_usd"]), held_usd=str(info["held_usd"]))
    require(closure == dict(certificate_sha256=info["certificate_sha256"], original_official_success=None,
                            fourth=expected, error_code=row.get("error_code"), confirmed_transient=failure, spending=spending),
            "Fourth reader has no matching certificate-linked reconciliation receipt")
    return failure


def _certificate(workspace, reg, task, arm, attempts, path, closure_path, expenses):
    """A technical recovery is eligible only after three confirmed provider failures and independent recovery evidence."""
    domain = reg["benchmark"]
    cert = read(path)
    protocol = workspace / "protocols/diagnostics" / (STUDY + ".json")
    profile = read_json(asset_bytes(workspace, read(protocol)["model_profile"]))
    allowed = {f"HTTP_{c}" for c in reg["approval"]["retry_http"]}
    require(cert["format"] == "agent-memory-five-form-transient-supplement/v1"
            and (cert["study"], cert["benchmark"], cert["task"], cert["arm"]) == (STUDY, domain, task, arm)
            and cert["registration_sha256"] == digest(canonical(reg))
            and cert["protocol_sha256"] == digest(protocol.read_bytes())
            and cert["original_approval_sha256"] == digest((workspace / "artifacts/approvals" / (STUDY + ".json")).read_bytes())
            and len(cert["original_attempts"]) == 3
            and cert["native_implementation"] == reg["implementation"] and cert["max_usd"] == reg["max_usd"],
            "Different technical supplement scope or original registration")
    latest, routes, original_runs, sessions, openings = {}, {}, set(), set(), set()
    for number, ((folder, sealed), recorded) in enumerate(zip(attempts[:3], cert["original_attempts"], strict=True), 1):
        require(sealed and recorded["attempt"] == number, "Supplement eligibility requires all three original closures")
        result_path, marker_path = folder / "result.json", folder.with_suffix(".json")
        r, marker = read(result_path), read(marker_path)
        require((marker["run_id"], r["task_id"], r["arm"]) == (r["run_id"], task, arm)
                and r["official_success"] is r["official_score"] is recorded["official_success"] is None
                and r["grading_status"] != "graded" and r["status"] == "error" and r["error_code"] in allowed
                and recorded["result_sha256"] == digest(result_path.read_bytes())
                and recorded["marker_sha256"] == digest(marker_path.read_bytes())
                and all(recorded[k] == r[k] for k in ("run_id", "session_id", "log_sha256", "error_code", "first_worker_request_sha256")),
                "Fourth reader supersedes a graded, nontechnical or differently sealed original attempt")
        log = RecordedDecisions(folder, r["run_id"], r["log_sha256"])
        grade, = log.of_type("outcome.scored")
        require(grade["payload"]["official_success"] is None and grade["payload"]["grading_status"] == r["grading_status"]
                and log.scan["starts"][r["run_id"]]["session_id"] == r["session_id"] and log.start["fresh_session"],
                "An original technical result disagrees with its journal")
        failure = _terminal_failure(log, r)
        role = failure["actor_role"]
        require(all(recorded[k] == v for k, v in failure.items()) and log.requests[0]["actor_role"] == "worker"
                and log.requests[0]["request_ref"]["sha256"] == r["first_worker_request_sha256"],
                "Original failure evidence or first worker request differs from the certificate")
        ledger = expenses.get(r["run_id"], [])
        require(len(ledger) == r["http_calls"] and [v["wire_sha256"] for v in ledger]
                == [q["request_ref"]["sha256"] for q in log.requests], "Original submissions differ from their cost ledger")
        usage_from_events(log.events.values(), reservations=ledger)
        date = datetime.fromisoformat(failure["failed_at_utc"])
        latest[role] = max(latest.get(role, date), date)
        route = failure["model"], failure["route"]
        require(routes.setdefault(role, route) == route, "Original attempts used different provider routes")
        original_runs.add(r["run_id"])
        sessions.add(r["session_id"])
        openings.add(r["first_worker_request_sha256"])
    preview = cert["first_wire_preview"]
    require(len(original_runs) == len(sessions) == 3 and len(openings) == 1 and preview["http_calls"] == 0
            and preview["first_worker_request_sha256"] in openings, "Original retries or fourth preview changed the first worker request")
    recovered, confirmations = set(), []
    for witness in cert["provider_recovery"]:
        role = witness["actor_role"]
        require(role in routes and role not in recovered and witness["benchmark"] in {"retail", "airline"}
                and witness["task"].isdecimal() and witness["arm"] in {"fact", "episode", "procedure", "lesson", "free", "select"}
                and type(witness["attempt"]) is int and 1 <= witness["attempt"] <= 4, "Invalid provider recovery witness")
        root = workspace / "runs" / STUDY / witness["benchmark"] / "readers"
        folder = safe_path(root, Path(witness["task"]) / witness["arm"] / f"attempt-{witness['attempt']}")
        r = read(folder / "result.json")
        require((r["task_id"], r["arm"], r["run_id"], r["log_sha256"]) ==
                (witness["task"], witness["arm"], witness["run_id"], witness["log_sha256"]),
                "Provider recovery witness belongs to another reader")
        log = RecordedDecisions(folder, r["run_id"], r["log_sha256"])
        start, _ = log.starts[witness["request_id"]]
        finished, = [e for e in log.of_type("model.request_finished") if e["payload"]["request_id"] == witness["request_id"]]
        req, response = start["payload"], finished["payload"]
        wire, reply = log.blobs.get(req["request_ref"]), log.blobs.get(response["response_ref"])
        require(req["actor_role"] == role and response["status"] == "response" and response["delivery_status"] == "response_received"
                and req["request_ref"]["sha256"] == witness["request_sha256"] and response["response_ref"]["sha256"] == witness["response_sha256"]
                and start["timestamp_utc"] == witness["requested_at_utc"] and finished["timestamp_utc"] == witness["received_at_utc"]
                and datetime.fromisoformat(start["timestamp_utc"]) > latest[role] and (wire["model"], wire["provider"]) == routes[role]
                and datetime.fromisoformat(finished["timestamp_utc"]) >= datetime.fromisoformat(start["timestamp_utc"])
                and witness["model"] == wire["model"] and witness["provider"] == reply.get("provider") == profile["endpoint_terms"][role]["provider_name"]
                and reply.get("model") in {profile["endpoint_terms"][role]["model"], profile["expected_revisions"][role]}
                and reply.get("choices") and reply["choices"][0]["message"]["role"] == "assistant",
                "Provider recovery differs from the later successful request")
        recovered.add(role)
        confirmations.append(datetime.fromisoformat(witness["received_at_utc"]))
    require(recovered == routes.keys(), "A failed provider did not have a verified successful later request")
    fourth = cert["assignment"]
    require((fourth["task_id"], fourth["arm"], fourth["phase"], fourth["repetition"], fourth["status"])
            == (task, arm, "solve", 1, "started") and fourth["run_id"] not in original_runs,
            "Technical supplement changed the native allocation or reused a run")
    require(all(w["run_id"] != fourth["run_id"] for w in cert["provider_recovery"]), "Fourth reader cannot establish its own eligibility")
    costs = expenses.get(fourth["run_id"], [])
    info = dict(certificate_path=str(path.relative_to(workspace)), certificate_sha256=digest(path.read_bytes()),
                original_attempts=cert["original_attempts"], provider_recovery=cert["provider_recovery"],
                supplement_run=fourth["run_id"], dispatched=len(attempts) == 4, closed=False, status="certified",
                supplement_success=None, **_expenses(costs))
    if len(attempts) == 3:
        require(not costs and not closure_path, "Unexpected supplement evidence before its assignment marker")
        return info
    folder, sealed = attempts[3]
    require(read(folder.with_suffix(".json")) == fourth, "Fourth reader marker differs from its prospective certificate")
    info["status"] = "open"
    if not sealed:
        require(not closure_path, "A supplement completion is missing its reader result")
        return info
    result_path = folder / "result.json"
    r = read(result_path)
    require(r["run_id"] == fourth["run_id"] and r["session_id"] not in sessions and r["first_worker_request_sha256"] in openings
            and digest((folder / "log.jsonl").read_bytes()) == r["log_sha256"], "A supplemental reader used different inputs or session")
    rec = RecordedDecisions(folder, r["run_id"], r["log_sha256"])
    first = rec.starts[rec.requests[0]["request_id"]][0]
    require(datetime.fromisoformat(first["timestamp_utc"]) > max(confirmations), "Fourth reader began before the provider recovery evidence")
    info.update(status="awaiting_reconciliation", supplement_result_sha256=digest(result_path.read_bytes()),
                supplement_log_sha256=r["log_sha256"], supplement_session=r["session_id"], supplement_error=r.get("error_code"),
                supplement_grading_status=r["grading_status"], supplement_termination=r["termination_reason"])
    if closure_path:
        failure = _reconciled(closure_path, info, r, folder, allowed)
        info.update(status="graded" if r["official_success"] is not None else "ungraded", closed=True,
                    supplement_success=r["official_success"], completion_sha256=digest(closure_path.read_bytes()),
                    supplement_confirmed_transient=failure)
    return info


def _episode(workspace, folder, reg, registration_hash, source, rule, task, arm, costs):
    result = read(folder / "result.json")
    rec = RecordedDecisions(folder, result["run_id"], result["log_sha256"])
    grade, = rec.of_type("outcome.scored")
    grade = grade["payload"]
    assignment = rec.state["assignments"][rec.run]
    require((assignment["task_id"], assignment["arm"], result["task_id"], result["arm"]) == (task, arm, task, arm)
            and grade["official_success"] is result["official_success"] and grade["grading_status"] == result["grading_status"]
            and rec.start["fresh_session"] and result["session_id"] == rec.scan["starts"][rec.run]["session_id"]
            and result["session_id"] != source["session_id"] and len(rec.of_type("run.ended")) == 1, "Incorrect reader identity or grade")
    payloads = [e["payload"] for e in rec.of_type("business.transition")]
    native, = [p for p in payloads if p.get("origin") == "forms.native_result"]
    require(all(native[k] == result[k] for k in ("termination_reason", "native_report_ref", "partial_trajectory_ref",
            "error_code")), "Result differs from its native report")
    control, = [p for p in payloads if p.get("origin") == "matched_trial.native_control"]
    receipt = rec.blobs.get(control["receipt_ref"])
    require(receipt["registration_sha256"] == registration_hash and receipt["source_run_id"] == source["run_id"]
            and receipt["source_log_sha256"] == source["log_sha256"] and receipt["native_sha256"] == reg["cases"][task]["native_sha256"],
            "Reader was not bound to its registered original native source")
    sources = reg["candidates"][task] if arm == "select" else [task]
    form = "free" if arm == "select" else arm
    banks = [reg["banks"][src][form] for src in sources]
    require(rec.items == [b["items"][0] for b in banks] and rec.start["source_run_ids"] == [b["run_id"] for b in banks],
            "The installed reader items or order changed")
    choices = worker_choices(folder, run_id=rec.run, evidence=(rec.scan, None, None))["choices"]
    if choices:
        first = choices[0]
        sha = source["first_worker_request_sha256"]
        first_original = read_json(asset_bytes(safe_path(workspace, source["journal"]), dict(path="blobs/sha256/" + sha, sha256=sha)))
        policy = MemoryPolicy(**assignment["policy"])
        require(policy.read_mode == ("on_demand" if arm == "select" else "preload")
                and (arm != "select" or policy.page_size == 3), "Different reader mode or catalog size")
        first_hash = _first_wire(first_original, policy, "" if arm == "select" else reg["preload_notice"],
                                 rec.items, dict(tool_descriptions=reg["lookup_tools"]))
        fields = [(f["item_id"], f["field"]) for f in first["visible_memory"]]
        expected = [] if arm == "select" else [(rec.items[0]["id"], "title"), (rec.items[0]["id"], "body")]
        require(sorted(fields) == sorted(expected) and first["request_ref"]["sha256"] == result["first_worker_request_sha256"] == first_hash,
                "First worker input or its treatment changed")
    ref = native["native_report_ref"] or native["partial_trajectory_ref"]
    report = rec.blobs.get(ref) if ref else None
    messages = report["messages"] if isinstance(report, dict) else report
    success = result["official_success"]
    normal = result["termination_reason"] in {"user_stop", "agent_stop"}
    fields, candidates = _trace(rec, choices, sources, banks, rule, normal, type(success) is bool)
    effort = episode_effort(dict(result=result), messages, choices)
    public = _public_effort(messages) if messages is not None else {}
    if normal and public:
        effort.update(public)
    first = first_decision_effort(rec.events.values(), token_breakdown=True, reservations=costs) or {}
    metrics = dict(requests=first.get("requests"), tokens=first.get("tokens"), usd=_number(first.get("usd")),
                   customer_turns=effort["customer_turns"], business_calls=effort["business_calls"])
    metrics.update(_first_worker_usage(rec, result["first_worker_request_sha256"]))
    for role in ROLES:
        role_values = first.get("by_role", {}).get(role, dict.fromkeys(DETAILS, 0) if first else {})
        metrics.update({f"{role}_{k}": role_values.get(k) for k in DETAILS})
    billing = usage_from_events(rec.events.values(), reservations=costs)
    known = sum((Decimal(v["reported_usd"]) for v in billing.values()), Decimal(0))
    require(known == Decimal(result["reported_cost_usd_decimal"]) == _expenses(costs)["reported_usd"],
            "Reader cost differs from the native ledger")
    return dict(official_success=success, official_grade=_official_breakdown(rec, grade),
                reader_run=rec.run, reader_session=result["session_id"],
                reader_journal_sha256=result["log_sha256"], first_worker_sha256=result["first_worker_request_sha256"],
                reader_journal=str((folder / "log.jsonl").relative_to(workspace)),
                observed_customer_turns=public.get("customer_turns"), observed_business_calls=public.get("business_calls"),
                effort_complete_public=bool(public) and (normal or type(success) is bool),
                termination=result["termination_reason"], error=result.get("error_code"), **fields,
                **{"reader_" + k: v for k, v in metrics.items()}), candidates


_CONTEXT = None


def _init(ctx):
    global _CONTEXT
    _CONTEXT = ctx


def _allocation(args):
    task, arm, attempts = args
    workspace, domain, reg, reg_hash, baseline, rules, pools, labels, expenses = _CONTEXT
    source = baseline[task]
    pool = pools[task]
    candidate_labels = labels.get(task, {})
    chance = _opportunities([candidate_labels.get(s, {}).get("label") for s in pool])
    state, data, traces, selected = "not_started", {}, {}, None
    all_entries, retry_entries, runs = [], [], []
    for number, (folder, sealed) in enumerate(attempts, 1):
        mark = read(folder.with_suffix(".json"))
        run = mark["run_id"]
        require((mark["task_id"], mark["arm"]) == (task, arm) and run not in runs, "Duplicate or misplaced attempt")
        runs.append(run)
        costs = expenses.get(run, [])
        all_entries.extend(costs)
        if number > 1:
            retry_entries.extend(costs)
        if not sealed:
            require(number == len(attempts), "Open reader was superseded")
            state = "unsealed"
            continue
        current = read(folder / "result.json")
        require(current["run_id"] == run and current["arm"] == arm and current["task_id"] == task, "Different attempt marker")
        if number < len(attempts):
            require(current["official_success"] is None and current.get("error_code") in {f"HTTP_{c}" for c in reg["approval"]["retry_http"]}
                    and digest((folder / "log.jsonl").read_bytes()) == current["log_sha256"], "Retried a scored or noneligible reader")
            continue
        data, traces = _episode(workspace, folder, reg, reg_hash, source, rules[task], task, arm, costs)
        selected = number
        state = "graded" if data["official_success"] is not None else "ungraded"
        if state == "ungraded" and number < reg["approval"]["max_attempts_per_slot"] and data["error"] in {
                f"HTTP_{code}" for code in reg["approval"]["retry_http"]}:
            state = "retry_pending"
    row = dict(benchmark=domain, task=task, arm=arm, reader_status=state, source_run=source["run_id"],
               source_session=source["session_id"], source_success=source["success"], source_journal=source["journal"],
               source_journal_sha256=source["log_sha256"], source_recovered=source["recovered"],
               source_recorded_usd=source["recorded_usd"], source_first_registered_tool=source["first_registered_tool"],
               source_official_grade=source["official_grade"],
               source_first_worker_sha256=source["first_worker_request_sha256"], attempts=len(attempts), selected_attempt=selected,
               attempt_run_ids=runs, **{"all_attempts_" + k: v for k, v in _expenses(all_entries).items()},
               **{"retry_" + k: v for k, v in _expenses(retry_entries).items()}, **data)
    if selected is not None:
        row.update({"selected_attempt_" + k: v for k, v in _expenses(expenses.get(runs[-1], [])).items()})
    row["transition"] = _transition(source["success"], data.get("official_success"))
    for k in METRICS:
        row["r1_" + k] = source[k]
        row.setdefault("reader_" + k, None)
        row["delta_" + k] = _subtract(row["reader_" + k], source[k])
    for flag in FLAGS:
        row.setdefault(flag, None)
    candidate_rows = []
    if arm == "select":
        row.update(chance)
        row["select_own_free_version"] = reg["banks"][task]["free"]["items"][0]["version"] if reg else None
        row["technical_missing_candidates"] = sum(v.get("basis") == "technical_missing" for v in candidate_labels.values())
        chosen = None
        for rank, src in enumerate(pool, 1):
            label = candidate_labels.get(src, {})
            bank = reg["banks"][src]["free"] if reg else {}
            item = bank["items"][0] if bank else {}
            if label and item:
                require(label["item_id"] == item["id"] and label["version_id"] == item["version"]
                        and label["journal_sha256"] == bank["journal_sha256"]
                        and label["item_sha256"] == digest(canonical(item))
                        and label["title_sha256"] == digest(item["title"].encode()) and label["body_sha256"] == digest(item["body"].encode()),
                        "Relevance label belongs to another writer or candidate")
            detail = traces.get(src, {})
            if detail.get("first_valid_selected") is True:
                require(chosen is None, "Multiple first valid selections")
                chosen = src
            candidate_rows.append(dict(benchmark=domain, task=task, rank=rank, candidate_task=src, own=src == task,
                writer_run=bank.get("run_id"), source_run=baseline[src]["run_id"], source_success=baseline[src]["success"],
                writer_journal_sha256=bank.get("journal_sha256"),
                item_id=item.get("id") or label.get("item_id"), version_id=item.get("version") or label.get("version_id"),
                title=item.get("title"), label=label.get("label"), **{k: label.get(k) for k in
                    ("basis", "reason", "target_field", "target_quote", "memory_field", "memory_quote", "evidence_attempt",
                     "item_sha256", "title_sha256", "body_sha256")},
                **{k: detail.get(k) for k in ITEM_TRACE}))
        chosen_label = candidate_labels.get(chosen, {}).get("label")
        row.update(chosen_task=chosen, chosen_label=chosen_label, chose_own=chosen == task if chosen else None,
                   chosen_source_success=baseline[chosen]["success"] if chosen else None,
                   chosen_item_id=data.get("first_valid_observed_item") if chosen else None)
        if chosen is not None:
            row["selection_status"] = ("technical_missing_label" if candidate_labels.get(chosen, {}).get("basis") == "technical_missing"
                                       else chosen_label or "unlabeled_choice")
        elif data.get("first_valid_observed_item"):
            row["selection_status"] = "earlier_response_unobserved"
        elif not data.get("trace_complete"):
            row["selection_status"] = "missing_trace"
        elif data.get("memory_get"):
            row["selection_status"] = "get_error_or_no_return"
        elif data.get("memory_list"):
            row["selection_status"] = "list_without_get"
        else:
            row["selection_status"] = "no_memory_tool_request"
        row["complied_with_valid_read"] = _compliance(row["first_valid_get"], row["get_body_in_worker_input"])
    elif reg:
        bank = reg["banks"][task][arm]
        item, = bank["items"]
        row.update(auto_item_id=item["id"], auto_item_version=item["version"], auto_item_title=item["title"],
                   auto_item_body_sha256=digest(item["body"].encode()), auto_item_body_chars=len(item["body"]),
                   auto_writer_run=bank["run_id"], **_body_vocabulary(item["body"], source["vocabulary"]))
    return row, candidate_rows


def _views(args):
    task, arm, attempts, cert_path, closure_path = args
    workspace, _, reg, _, _, _, _, _, expenses = _CONTEXT
    require(len(attempts) <= 4 and (len(attempts) <= 3 or cert_path is not None),
            "A fourth reader requires its prospective technical supplement certificate")
    base, candidates = _allocation((task, arm, attempts[:3]))
    if not cert_path:
        return base, candidates, None, None, None
    require(reg["approval"]["max_attempts_per_slot"] == len(attempts[:3]) == 3
            and base["reader_status"] == "ungraded" and base["selected_attempt"] == 3 and base.get("official_success") is None,
            "A technical supplement cannot replace an originally scored or unexhausted slot")
    info = _certificate(workspace, reg, task, arm, attempts, cert_path, closure_path, expenses)
    if not info["closed"]:
        return base, candidates, None, None, info
    effective, effective_candidates = _allocation((task, arm, attempts))
    require(effective["selected_attempt"] == 4 and effective["reader_run"] == info["supplement_run"]
            and effective.get("official_success") is info["supplement_success"], "Fourth reader differs from the recovery receipt")
    return base, candidates, effective, effective_candidates, info


def _pair_rows(rows):
    by_task = defaultdict(dict)
    for row in rows:
        by_task[row["task"]][row["arm"]] = row
    result = []
    for task, arms in by_task.items():
        auto, select = arms["free"], arms["select"]
        a, b = auto.get("official_success"), select.get("official_success")
        require(auto["source_run"] == select["source_run"], "The matched readers have different baselines")
        pair = dict(benchmark=auto["benchmark"], task=task, memory_group=auto["memory_group"], source_run=auto["source_run"],
                    source_success=auto["source_success"], auto_run=auto.get("reader_run"), select_run=select.get("reader_run"),
                    auto_success=a, select_success=b, auto_r1_transition=auto["transition"], select_r1_transition=select["transition"],
                    transition=_transition(a, b), delta_success=_subtract(b, a),
                    lower=(int(b) if b is not None else 0) - (int(a) if a is not None else 1),
                    upper=(int(b) if b is not None else 1) - (int(a) if a is not None else 0),
                    auto_free_version=auto.get("auto_item_version"), select_own_free_version=select.get("select_own_free_version"),
                    selection_status=select["selection_status"], chosen_task=select.get("chosen_task"),
                    chose_own=select.get("chose_own"), body_before_registered_action=select.get("body_before_registered_action"))
        require(pair["auto_free_version"] == pair["select_own_free_version"], "Free and select did not share the same own item")
        for k in METRICS:
            left, right = auto["reader_" + k], select["reader_" + k]
            pair.update({"r1_" + k: auto["r1_" + k], "auto_" + k: left, "select_" + k: right, "delta_" + k: _subtract(right, left)})
        result.append(pair)
    return result


def _stats(values):
    values = list(values)
    known = [float(v) for v in values if v is not None]
    return dict(n=len(known), missing=len(values) - len(known), mean=mean(known) if known else None,
                median=median(known) if known else None)


def _flag(rows, key):
    vals = [r.get(key) for r in rows]
    yes, no = sum(v is True for v in vals), sum(v is False for v in vals)
    return dict(yes=yes, no=no, missing=len(vals)-yes-no, rate=yes/(yes+no) if yes+no else None)


def _transition_groups(rows, measurements):
    groups = {}
    for state in (*TRANSITIONS, "missing"):
        members = [r for r in rows if r["transition"] == state]
        groups[state] = dict(count=len(members), measurements={k: _stats(r.get(k) for r in members) for k in measurements})
    return groups


def _choice_summary(rows):
    counts = Counter(r["selection_status"] for r in rows)
    hits, wrong = counts["relevant"], counts["unrelated"]
    opportunity = [r for r in rows if r["opportunity"] == "known_relevant"]
    # A completed episode with no valid selection contributes zero assignment-level hits.
    undecided = {"indeterminate", "technical_missing_label", "unlabeled_choice", "earlier_response_unobserved", "missing_trace"}
    verified_hits = sum(r["selection_status"] == "relevant" for r in opportunity)
    uncertain = sum(r["selection_status"] in undecided for r in opportunity)
    clean_opportunity = [r for r in opportunity if r["indeterminate_candidates"] == 0]
    clean_hits = sum(r["selection_status"] == "relevant" for r in clean_opportunity)
    classified = [r for r in opportunity if r["selection_status"] in {"relevant", "unrelated"}]
    classified_clean = [r for r in classified if r["indeterminate_candidates"] == 0]
    def choice_vs_chance(group):
        hits = sum(r["selection_status"] == "relevant" for r in group)
        accuracy = hits / len(group) if group else None
        lower = mean(r["chance_lower"] for r in group) if group else None
        upper = mean(r["chance_upper"] for r in group) if group else None
        return dict(selected=len(group), hits=hits, accuracy=accuracy, chance_lower=lower, chance_upper=upper,
                    chance=lower if lower == upper else None,
                    accuracy_minus_chance_bounds=[accuracy-upper, accuracy-lower] if group else None)
    return dict(assigned=len(rows), dispositions=dict(sorted(counts.items())), opportunities=dict(Counter(r["opportunity"] for r in rows)),
                dispositions_by_opportunity={k: dict(Counter(r["selection_status"] for r in rows if r["opportunity"] == k))
                    for k in ("known_relevant", "indeterminate", "none_relevant")},
                technical_missing_candidates=sum(r["technical_missing_candidates"] for r in rows),
                first_valid_classified_on_known_opportunity=choice_vs_chance(classified),
                first_valid_classified_on_fully_labeled_known_opportunity=choice_vs_chance(classified_clean),
                first_valid_chose_own=_flag(rows, "chose_own"),
                first_valid_classified=dict(hits=hits, unrelated=wrong, classified=hits+wrong,
                    accuracy=hits/(hits+wrong) if hits+wrong else None),
                any_verified_relevant=dict(assigned=len(opportunity), observed_hits=verified_hits, unresolved=uncertain,
                    observed_hit_rate=verified_hits/len(opportunity) if opportunity else None,
                    missing_bounds=[verified_hits/len(opportunity), (verified_hits+uncertain)/len(opportunity)] if opportunity else None,
                    chance_lower=_stats(r["chance_lower"] for r in opportunity),
                    chance_upper=_stats(r["chance_upper"] for r in opportunity)),
                fully_labeled_with_relevant=dict(assigned=len(clean_opportunity), observed_hits=clean_hits,
                    observed_hit_rate=clean_hits/len(clean_opportunity) if clean_opportunity else None,
                    chance=_stats(r["chance"] for r in clean_opportunity)),
                chance_fully_labeled=_stats(r["chance"] for r in rows), chance_lower=_stats(r["chance_lower"] for r in rows),
                chance_upper=_stats(r["chance_upper"] for r in rows), compliance=_flag(rows, "complied_with_valid_read"),
                returned_but_no_answered_body=sum(r["first_valid_get"] is True and r["body_in_worker_input"] is False for r in rows),
                returned_body_delivery_unobserved=sum(r["first_valid_get"] is True and r["body_in_worker_input"] is None for r in rows),
                timing={key: _stats(r.get(key) for r in rows) for key in
                    ("first_list_step", "first_valid_get_step", "first_valid_get_prior_business_calls",
                     "first_valid_get_customer_inputs", "first_body_input_step", "first_body_input_prior_business_calls",
                     "decision_step", "first_business_step")})


def _domain_summary(rows, pairs):
    from agent_memory_eval.analysis.cohort_bootstrap import CohortBootstrap, interval
    arms = {}
    for arm in dict.fromkeys(r["arm"] for r in rows):
        group = [r for r in rows if r["arm"] == arm]
        measures = [prefix + field for prefix in ("r1_", "reader_", "delta_") for field in METRICS]
        arms[arm] = dict(assigned=len(group), reader_status=dict(Counter(r["reader_status"] for r in group)),
                         success=_flag(group, "official_success"), exposure={k: _flag(group, k) for k in FLAGS},
                         transition_counts=dict(Counter(r["transition"] for r in group)),
                         effort={k: _stats(r.get(k) for r in group) for k in measures},
                         transitions=_transition_groups(group, measures))
    selected = [r for r in rows if r["arm"] == "select"]
    observed = defaultdict(list)
    for pair in pairs:
        if pair["delta_success"] is not None:
            observed[pair["memory_group"]].append(pair["delta_success"])
    bs = CohortBootstrap(p["memory_group"] for p in pairs)
    require(len(bs.groups) == {"retail": 38, "airline": 16}[rows[0]["benchmark"]], "Unexpected memory-sharing groups")
    numeric = [prefix + field for prefix in ("auto_", "select_", "delta_") for field in METRICS]
    primary = dict(assigned=len(pairs), transitions=_transition_groups(pairs, numeric),
                   transition_counts=dict(Counter(p["transition"] for p in pairs)),
                   paired_effort={k: _stats(p[k] for p in pairs) for k in numeric},
                   graded_pairs_effort={k: _stats(p[k] for p in pairs if p["delta_success"] is not None) for k in numeric},
                   jointly_successful_effort={k: _stats(p[k] for p in pairs if p["transition"] == "success_to_success") for k in numeric},
                   paired_official_success_delta=_stats(p["delta_success"] for p in pairs),
                   all_assigned_missing_bounds=[mean(p[k] for p in pairs) for k in ("lower", "upper")],
                   bootstrap=dict(bs.design(), observed_groups=len(observed), **interval(bs.estimates(observed), len(observed))))
    return dict(arms=arms, selection=_choice_summary(selected), select_minus_free=primary)


def _writer_cost(parent):
    path = parent / "writers/completion.json"
    if not path.is_file():
        return None
    stages = read(path)["stages"]
    result = {}
    for label, entries in (("all", list(stages.values())), ("retry", [v for k, v in stages.items() if "/write-retry-" in k])):
        result[label] = dict(reported_usd=str(sum((Decimal(v["reported"]) for v in entries), Decimal(0))),
                             held_usd=str(sum((Decimal(v["held"]) for v in entries), Decimal(0))),
                             http_calls=sum(v["http"] for v in entries))
    return result


def _baseline_inputs(workspace, spec):
    release = read_json(asset_bytes(workspace, spec["first_pass_release"]))
    released = list(_csv(asset_bytes(workspace, release["writer_inputs"])))
    review = {(r["benchmark"], r["task"]): r for r in released}
    require(len(review) == len(released), "Duplicate released task")
    historical = workspace / "artifacts/studies/own-mixed-readers-final-01"
    summary = read(historical / "summary.json")
    old_hash = summary["reader_allocations_sha256"]
    values = _csv(asset_bytes(historical, dict(path="reader-allocations.csv", sha256=old_hash)))
    old = {}
    for row in values:
        key = row["benchmark"], row["task"]
        if key[0] not in spec["benchmarks"]:
            continue
        evidence = {k: v for k, v in row.items() if k.startswith("first_pass_") or k == "memory_group"}
        require(old.setdefault(key, evidence) == evidence, "Duplicate historical rows disagree on the first pass")
    return old, review, dict(writer_inputs=release["writer_inputs"], first_pass_metrics_sha256=old_hash)


def _domain(workspace, spec, domain, old, review, workers, allow_incomplete):
    parent = workspace / "runs" / STUDY / domain
    readers = parent / "readers"
    baseline, rules, pools = _sources(workspace, spec, domain, old, review)
    tasks = list(baseline)
    reg_file = readers / "registration.json"
    reg = read(reg_file) if reg_file.is_file() else {}
    sealed_domain = (readers / "completion.json").is_file()
    require(allow_incomplete or sealed_domain, f"{domain} has no reader completion; use --allow-incomplete for a partial extract")
    reg_hash = digest(canonical(reg)) if reg else None
    if reg:
        require(reg["id"] == STUDY and reg["benchmark"] == domain and reg["tasks"] == tasks and reg["candidates"] == pools
                and all(reg["sources"][t]["run_id"] == baseline[t]["run_id"] and reg["sources"][t]["log_sha256"] == baseline[t]["log_sha256"]
                        for t in tasks), "Reader registration differs from the official released tasks")
        for bench, ref in reg["relevance_seals"].items():
            require(ref["path"] == f"runs/{STUDY}/{bench}/relevance/labels.json", "Unexpected relevance source path")
            asset_bytes(workspace, ref)
    if sealed_domain:
        done = read(readers / "completion.json")
        require(done["registration_sha256"] == reg_hash and done["tasks"] == len(tasks)
                and done["slots"] == len(tasks)*len(spec["arms"]), "Incomplete or changed reader completion")
    label_path = parent / "relevance/labels.json"
    release = read(label_path) if label_path.is_file() else {}
    labels = release.get("tasks", {})
    require(not reg or release and reg["relevance_seal"]["sha256"] == digest(label_path.read_bytes()),
            "Reader used a different blind relevance release")
    if release:
        require(labels.keys() == set(tasks) and all(set(labels[t]) == set(pools[t]) for t in tasks),
                "Relevance release does not cover the registered candidates")
    work = []
    for task in tasks:
        for arm in spec["arms"]:
            attempts = _attempts(readers, task, arm)
            folder = readers / "transient-supplement" / task / arm
            cert, closure = folder / "registration.json", folder / "completion.json"
            require(not closure.is_file() or cert.is_file(), "A supplement completion lacks its registration")
            work.append((task, arm, attempts, cert if cert.is_file() else None, closure if closure.is_file() else None))
    registered_paths = {readers / "transient-supplement" / task / arm / "registration.json"
                        for task in tasks for arm in spec["arms"]}
    require(set(readers.glob("transient-supplement/*/*/registration.json")) <= registered_paths,
            "Supplement certificate outside registered tasks or arms")
    expenses = read_run_reservations(readers / "expenses.jsonl")
    ctx = workspace, domain, reg, reg_hash, baseline, rules, pools, labels, expenses
    if workers == 1 or not any(a for _, _, a, _, _ in work):
        _init(ctx)
        items = list(map(_views, work))
    else:
        with ProcessPoolExecutor(max_workers=workers, initializer=_init, initargs=(ctx,)) as pool:
            items = list(pool.map(_views, work, chunksize=2))
    rows, candidates, effective_rows, supplement_rows = [], [], [], []
    for row, observed, supplemented, reobserved, info in items:
        chosen = supplemented or row
        group = old[domain, row["task"]]["memory_group"]
        row["memory_group"] = chosen["memory_group"] = group
        row.update(supplement_certified=bool(info), supplement_status=info["status"] if info else None,
                   supplement_cert_sha256=info["certificate_sha256"] if info else None,
                   supplement_run=info["supplement_run"] if info else None,
                   supplement_success=info["supplement_success"] if info else None,
                   supplement_error=info.get("supplement_error") if info else None,
                   supplemented_selected_attempt=chosen["selected_attempt"], supplemented_reader_run=chosen.get("reader_run"),
                   supplemented_success=chosen.get("official_success"), supplemented_transition=chosen["transition"])
        if row["arm"] == "select":
            row.update({"supplemented_" + k: chosen.get(k) for k in CHOICE_RESULT})
        for k, v in _expenses([]).items():
            row["supplement_" + k] = info[k] if info else v
        rows.append(row)
        effective_rows.append(chosen)
        if info:
            supplement_rows.append(dict(benchmark=domain, task=row["task"], arm=row["arm"],
                original_selected_run=row.get("reader_run"), original_success=row.get("official_success"), original_error=row.get("error"),
                original_attempt_run_ids=row["attempt_run_ids"], **info,
                **{"original_" + k: row["all_attempts_" + k] for k in _expenses([])},
                **{"combined_" + k: row["all_attempts_" + k] + info[k] for k in _expenses([])},
                **{"supplemented_" + k: chosen.get(k) for k in ("selected_attempt", "official_success", "official_grade", "transition", *FLAGS, *CHOICE_RESULT)},
                **{"supplemented_" + k: chosen.get("reader_" + k) for k in METRICS}))
        for candidate, current in zip(observed, reobserved or observed, strict=True):
            require(candidate["candidate_task"] == current["candidate_task"], "Fourth reader has a different candidate")
            candidate.update(supplement_certified=bool(info), **{"supplemented_" + k: current.get(k) for k in ITEM_TRACE})
            candidates.append(candidate)
    for row in candidates:
        receipt = release.get("receipts", {}).get(row["task"], {})
        n = row["evidence_attempt"]
        attempt = receipt["attempts"][n-1] if n else {}
        row.update(judge_packet_sha256=receipt.get("packet_sha256"),
                   judge_request_sha256=attempt.get("request_sha256"), judge_response_sha256=attempt.get("response_sha256"))
    sessions, attempts = set(), set()
    for row in rows:
        new_runs = set(row["attempt_run_ids"])
        if row["supplement_run"]:
            require(row["supplement_run"] not in new_runs, "A fourth attempt reused an original run")
            new_runs.add(row["supplement_run"])
        require(attempts.isdisjoint(new_runs), "Reader run reused in another slot")
        attempts.update(new_runs)
        if row.get("reader_session"):
            s = row["reader_session"]
            require(s not in sessions, "Reader session reused in another slot")
            sessions.add(s)
    for info in supplement_rows:
        session = info.get("supplement_session")
        if session:
            require(session not in sessions, "A fourth reader reused another reader session")
            sessions.add(session)
    operational_views = []
    if sealed_domain:
        for name, view in (("registered", rows), ("supplemented", effective_rows)):
            counts = Counter(r.get("official_success") for r in view)
            if all(done["counts"].get(k, 0) == counts[v] for k, v in (("success", True), ("failure", False), ("ungraded", None))):
                operational_views.append(name)
        require(operational_views and all(r["reader_status"] in {"graded", "ungraded"} for r in rows)
                and not expenses.keys() - attempts, "Final count, sealed attempt coverage or expense owner changed")
    pairs = _pair_rows(rows)
    effective_pairs = _pair_rows(effective_rows)
    for pair, other in zip(pairs, effective_pairs, strict=True):
        pair.update({f"supplemented_{k}": other[k] for k in ("auto_run", "select_run", "auto_success", "select_success",
                    "transition", "delta_success", "lower", "upper", *("delta_" + field for field in METRICS))})
    totals = _expenses([e for charges in expenses.values() for e in charges])
    require(totals["reported_usd"] + totals["held_usd"] <= Decimal(spec["benchmarks"][domain]["reader_max_usd"]), "Reader cap exceeded")
    fourth_costs = {k: sum((r[k] for r in supplement_rows), v) for k, v in _expenses([]).items()}
    first_three_costs = {k: sum((r["all_attempts_" + k] for r in rows), v) for k, v in _expenses([]).items()}
    if sealed_domain:
        require(all(totals[k] == first_three_costs[k] + fourth_costs[k] for k in totals), "Original and fourth charges do not reconcile")
    recovered = [r for r in supplement_rows if r["closed"] and r["supplement_success"] is not None]
    ungraded = [r for r in supplement_rows if r["closed"] and r["supplement_success"] is None]
    return rows, candidates, pairs, supplement_rows, dict(_domain_summary(rows, pairs), reader_stage_complete=sealed_domain,
        original_endpoint="Most recent original attempt among registered attempts 1–3",
        supplemented_stage_complete=sealed_domain and all(r["closed"] for r in supplement_rows),
        technical_supplement=dict(certified=len(supplement_rows), started=sum(r["dispatched"] for r in supplement_rows),
            sealed=sum(r["closed"] for r in supplement_rows), recovered_grades=len(recovered),
            still_ungraded=len(ungraded), ungraded_reasons=dict(Counter(r["supplement_error"] or r["supplement_termination"] for r in ungraded)),
            new_success=sum(r["supplement_success"] is True for r in recovered),
            new_failure=sum(r["supplement_success"] is False for r in recovered), costs=fourth_costs),
        supplemented=_domain_summary(effective_rows, effective_pairs), operational_completion_matches=operational_views,
        registered_tasks=len(tasks), source_recoveries=sum(s["recovered"] for s in baseline.values()),
        reader_registration_sha256=reg_hash, labels_sha256=digest(label_path.read_bytes()) if release else None,
        costs=dict(writers=_writer_cost(parent), relevance=release.get("finance"), readers=totals, original_readers=first_three_costs,
                   reader_retries={k: sum(r["retry_"+k] for r in rows) + fourth_costs[k] for k in totals},
                   original_reader_retries={k: sum(r["retry_"+k] for r in rows) for k in totals}, fourth_reader_attempts=fourth_costs,
                   historical_final_first_pass_reported_usd=sum(s["recorded_usd"] for s in baseline.values())))


def _write_csv(path, rows):
    keys = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=keys, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: json.dumps(v, ensure_ascii=False, separators=(",", ":")) if isinstance(v, (list, dict)) else v
                             for k, v in row.items()})


def _transition_effort_rows(domain, summary):
    rows = []
    for endpoint, view in (("registered", summary), ("supplemented", summary["supplemented"])):
        policies = [("no_memory", arm, info) for arm, info in view["arms"].items()]
        policies.append(("free", "select", view["select_minus_free"]))
        for reference, target, info in policies:
            for transition in TRANSITIONS:
                cell = info["transitions"][transition]
                row = dict(benchmark=domain, endpoint=endpoint, reference=reference, target=target,
                           transition=transition, graded_pairs=cell["count"])
                for metric in METRICS:
                    values = cell["measurements"]["delta_" + metric]
                    for name in ("n", "median", "mean"):
                        row[name + "_delta_" + metric] = values[name]
                rows.append(row)
    return rows


def analyze(workspace, output, *, workers=4, allow_incomplete=False):
    workspace, output = Path(workspace).resolve(), Path(output).resolve()
    protocol = workspace / "protocols/diagnostics" / (STUDY + ".json")
    spec = read(protocol)
    require(workers >= 1 and spec["id"] == STUDY, "Invalid worker count or study")
    old, review, provenance = _baseline_inputs(workspace, spec)
    all_rows, all_candidates, all_pairs, all_supplements, effort_rows = [], [], [], [], []
    summary = dict(format="retail-airline-five-form-policy-analysis/v1", study=STUDY,
                   protocol_sha256=digest(protocol.read_bytes()), baseline_inputs=provenance, benchmarks={},
                   units=dict(token_scope="Worker and user simulator from first worker request; excludes opening generation and grading.",
                              first_worker_input_tokens="Provider usage.prompt_tokens of the exact first worker wire, with cached_tokens from prompt_tokens_details when reported. Worker requests count submitted requests throughout the episode.",
                              observed_input="Immutable manifest field on an answered worker request.",
                              effort_delta="Reader minus matched first pass; primary pairs are select minus free automatic.",
                              reporting_views="Reader/candidate/pair main columns and benchmark arms, selection and select_minus_free use attempts 1–3. Supplemented columns and benchmark.supplemented use reconciled fourth attempts only for certified original technical missingness.",
                              timing="Worker steps are one-based; exposure on a decision-producing request precedes that decision.",
                              decision="Registered first matching tool, or first public worker response on official-only tasks.",
                              chance="Relevant candidates divided by three; bounds count unknown candidates as unrelated or relevant."))
    for domain in spec["benchmarks"]:
        rows, candidates, pairs, supplements, local = _domain(workspace, spec, domain, old, review, workers, allow_incomplete)
        all_rows.extend(rows)
        all_candidates.extend(candidates)
        all_pairs.extend(pairs)
        all_supplements.extend(supplements)
        effort_rows.extend(_transition_effort_rows(domain, local))
        summary["benchmarks"][domain] = local
    summary["original_complete"] = all(v["reader_stage_complete"] for v in summary["benchmarks"].values())
    summary["complete"] = all(v["supplemented_stage_complete"] for v in summary["benchmarks"].values())
    require(allow_incomplete or summary["complete"], "A certified fourth attempt still needs its closure; use --allow-incomplete for partial results")
    output.mkdir(parents=True, exist_ok=True)
    if (output / "summary.json").exists():
        previous = read(output / "summary.json")
        require(previous["format"] == summary["format"] and (not previous["complete"] or summary["complete"]),
                "Choose a different output directory for this partial extraction")
    with TemporaryDirectory(dir=output) as temp:
        tmp = Path(temp)
        files = {}
        datasets = [("reader-allocations.csv", all_rows), ("candidate-relevance.csv", all_candidates),
                    ("free-vs-select-pairs.csv", all_pairs), ("transition-effort.csv", effort_rows)]
        if all_supplements:
            datasets.append(("technical-supplements.csv", all_supplements))
        for name, entries in datasets:
            _write_csv(tmp / name, entries)
            files[name] = dict(rows=len(entries), sha256=digest((tmp / name).read_bytes()))
        summary["files"] = files
        (tmp / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\n")
        for name in (*files, "summary.json"):
            (tmp / name).replace(output / name)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=ROOT)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--allow-incomplete", action="store_true", help="Include unstarted or open allocations with missing evidence")
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    out = args.out_dir or workspace / "artifacts/studies" / STUDY
    summary = analyze(workspace, out, workers=args.workers, allow_incomplete=args.allow_incomplete)
    print(json.dumps(dict(complete=summary["complete"], files=summary["files"], out_dir=str(out)), ensure_ascii=False))
