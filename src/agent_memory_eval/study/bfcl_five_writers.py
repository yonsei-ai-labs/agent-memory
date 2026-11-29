"""Five independent memories of each released BFCL first pass in the registered subset."""

from collections import Counter
import csv
from io import StringIO
from pathlib import Path

from agent_memory_eval.analysis.recorded_decisions import require, sealed_bytes
from agent_memory_eval.contracts.core import ContractError, canonical, digest, read_json
from agent_memory_eval.contracts.validation import inspect_journal
from agent_memory_eval.experiments.paired_repetitions import FORMS
from agent_memory_eval.memory.writing import (
    REQUIRED_STORE_CONTRACT, WriterFeedback, _experience, public_message, writer_inputs,
    writer_reply_error, writer_template,
)
from agent_memory_eval.recording.assets import asset_bytes, asset_text
from agent_memory_eval.recording.journal import BlobStore, safe_path
from agent_memory_eval.recording.provenance import public_assistant_message
from agent_memory_eval.study.adapters import adapter_for
from agent_memory_eval.study.adapters.bfcl_transfer import audited_baseline, run_events, run_key
from agent_memory_eval.study.plan import content_text
from agent_memory_eval.study.transfer import OUTCOME_LINES
from agent_memory_eval.study.writer_stage import writer_sources


def _instructions(root, protocol, source_plan):
    previous = read_json(asset_bytes(root, protocol["reference_frame"]))
    require(tuple(protocol["forms"]) == tuple(previous["forms"]) == FORMS
            and previous["form_plan"] == protocol["forms_plan"]
            and previous["first_pass_release"] == protocol["first_pass_release"]
            and previous["model_profile"] == protocol["model_profile"] == source_plan["models"]["profile"],
            "The source release, worker or five writing forms differ from the registered comparison")
    template = read_json(asset_bytes(root, protocol["forms_plan"]))["writing"]
    source = source_plan["writing"]
    common = content_text(root, template["instruction"])
    require(common == content_text(root, source["instruction"])
            and template["feedback"] == source["feedback"] == "result_only"
            and tuple(template["representations"]) == FORMS and set(source["representations"]) == {"fact", "lesson"},
            "The original common writer instruction, forms or feedback changed")
    forms = {form: content_text(root, item) for form, item in template["representations"].items()}
    suffixes = set()
    for form, item in source["representations"].items():
        instruction = content_text(root, item)
        require(instruction.startswith(forms[form] + " "), "BFCL source form differs from the five-form comparison")
        suffixes.add(instruction[len(forms[form]):])
    require(len(suffixes) == 1 and all(line in next(iter(suffixes)) for line in OUTCOME_LINES.values()),
            "The previous BFCL writers must share the original full-task outcome instruction")
    suffix, = suffixes
    return {form: common + "\n" + text + suffix for form, text in forms.items()}


def _roster(root, protocol, native):
    rows = list(csv.DictReader(StringIO(asset_text(root, protocol["roster"]))))
    members = {
        directory: [task for task, _, _ in jobs] for directory, jobs in native["journals"].items()
        if any(native["cases"][task][0] == "live_relevance" for task, _, _ in jobs)
    }
    cohort = protocol["cohort"]
    task_ids = {t for tasks in members.values() for t in tasks}
    require(len(members) == cohort["components"] and len(task_ids) == len(rows) == cohort["questions"] == 45
            and {r["target_id"] for r in rows} == task_ids
            and Counter(r["bfcl_category"] for r in rows) == {k: cohort[k] for k in ("live_relevance", "irrelevance")},
            "The roster must contain every member of the registered call-required components exactly once")
    candidate_count = protocol["candidate_count"]
    for r in rows:
        task = r["target_id"]
        group = members.get("cohort/" + r["registered_group_anchor"], [])
        pool = [r[f"candidate_{i}"] for i in range(1, candidate_count + 1)]
        require(task in group and len(set(pool)) == len(pool) == candidate_count == 3
                and set(pool) == set(group) and pool == native["pools"][task, 1]
                and native["cases"][task][0] == r["bfcl_category"],
                f"The BFCL group, candidate order or category differs for {task}")
    return rows


def _source(folder, scan, task, binding, study, native):
    run = binding["run_id"]
    require(run == run_key(study, task, 1, "source") and run in scan["starts"]
            and scan["starts"][run]["record_kind"] == "observed", f"Unregistered BFCL source for {task}")
    # The existing BFCL auditor verifies the public start, full hosted wire, input manifest and native grade.
    baseline = audited_baseline(folder, (scan, None, study), run, task, 1, 1, native, None)
    require(type(binding["success"]) is bool and baseline["success"] is binding["success"]
            and baseline["termination_reason"] == "business_decision", f"Released BFCL outcome differs for {task}")
    blobs = BlobStore(folder)
    events = run_events(scan, run)
    request, = [e["payload"] for e in events if e["type"] == "model.request_started"]
    finish, = [e["payload"] for e in events if e["type"] == "model.request_finished"]
    wire = blobs.get(request["request_ref"])
    require(finish["delivery_status"] == "response_received" and finish["status"] == "response"
            and digest(canonical(wire)) == baseline["first_worker_sha256"], "Unobserved or changed source request")
    raw = blobs.get(finish["response_ref"])
    experience = _experience(blobs, scan, run)
    feedback = WriterFeedback("result_only")
    messages = writer_inputs(blobs, scan, experience, feedback)
    # Native BFCL sometimes puts a task-specific system turn before the question.
    native_messages = wire["messages"][1:]
    public_reply = public_message(public_assistant_message(raw["choices"][0]["message"]))
    context = dict(kind="past_public_experience", task_context=native_messages[0],
                   messages=[*native_messages[1:],
                             dict(role="system", content=canonical(dict(available_functions=wire["tools"])).decode()),
                             public_reply])
    wanted = [dict(role="user", content=canonical(value).decode()) for value in (context, feedback.message(baseline["success"]))]
    require(experience["source_commit_sha256"] == binding["seal"] and messages == wanted
            and digest(messages[0]["content"].encode()) == binding["public_context_sha256"],
            f"Released BFCL public writer input or source seal differs for {task}")
    require(finish["usage"] == raw["usage"], "Source token receipt differs from the provider response")
    return dict(task=task, category=native["cases"][task][0], pool=native["pools"][task, 1],
                source_run=run, source_seal=binding["seal"], source_success=binding["success"],
                public_context_sha256=binding["public_context_sha256"], writer_messages=messages,
                first_wire=wire, first_worker_request_sha256=baseline["first_worker_sha256"],
                source_session=scan["starts"][run]["session_id"], source_usage=finish["usage"])


def _writer_wire(task_data, form):
    model = {k: v for k, v in task_data["first_wire"].items() if k not in {"tools", "messages"}}
    wire = writer_template(model, task_data["writer_instructions"][form], completion_contract=REQUIRED_STORE_CONTRACT)
    wire["messages"] = [wire.pop("system"), *task_data["writer_messages"]]
    return wire


def prepare(root, protocol):
    """Reopen only source-phase journal prefixes and prepare the exact 225 single-turn writers."""
    root = Path(root).resolve()
    require(protocol["id"] == "bfcl-five-forms-45-01", "Unexpected BFCL five-form protocol")
    plan = read_json(asset_bytes(root, protocol["source_plan"]))
    require(plan["benchmark"]["adapter"] == "bfcl-relevance", "Expected the hosted official BFCL cohort")
    instructions = _instructions(root, protocol, plan)
    registration, sources, meta = writer_sources(plan, root, root, protocol["first_pass_release"])
    native = adapter_for(plan).resolve(plan, root, root)
    require(read_json(asset_bytes(root, protocol["source_registration"])) == registration
            and protocol["source_registration"]["sha256"] == meta["source_registration_sha256"]
            and native["record"] == registration["preflight"]
            and native["record"]["revision"] == protocol["cohort"]["native_revision"],
            "The released source registration differs from the pinned BFCL questions, tools or candidate pools")
    rows = _roster(root, protocol, native)
    dest = safe_path(root, Path("runs") / plan["id"])
    checkpoint = read_json(asset_bytes(dest, dict(path="through-source.json", sha256=meta["source_checkpoint_sha256"])))
    require(checkpoint["registration.json"]["sha256"] == meta["source_registration_sha256"],
            "The BFCL source checkpoint refers to another registration")
    result, scans = {}, {}
    for row in rows:
        task, group = row["target_id"], row["registered_group_anchor"]
        folder = safe_path(dest, "cohort/" + group)
        if group not in scans:
            ref = checkpoint[f"cohort/{group}/log.jsonl"]
            scan = inspect_journal(sealed_bytes(folder / "log.jsonl", ref["sha256"], ref["bytes"]))
            require(not (scan["tail_bytes"] or scan["incomplete_runs"] or scan["pending_requests"])
                    and all(e["experiment_id"] == plan["id"] and e["condition_id"] == "no_memory"
                            for e in scan["starts"].values()), "Unexpected activity in the BFCL source prefix")
            scans[group] = scan
        data = _source(folder, scans[group], task, sources[task], plan["id"], native)
        data.update(group=group, writer_instructions=instructions)
        wires = {form: canonical(_writer_wire(data, form)) for form in protocol["forms"]}
        require(max(map(len, wires.values())) <= plan["limits"]["max_input_bytes"], "Writer input exceeds its limit")
        data["writer_input_sha256"] = {form: digest(wire) for form, wire in wires.items()}
        result[task] = data
    require(len({s["source_session"] for s in result.values()}) == len(result), "BFCL first passes share a session")
    return result


def _stored_item(raw, success):
    require(isinstance(raw, dict) and isinstance(raw.get("choices"), list) and len(raw["choices"]) == 1,
            "Expected one complete writer choice")
    choice = raw["choices"][0]
    require(isinstance(choice, dict) and isinstance(choice.get("message"), dict), "Missing writer message")
    error = writer_reply_error(raw, require_finish_reason=True)
    if error:
        raise ContractError(error)
    message = public_assistant_message(choice["message"])
    calls = message.get("tool_calls") or []
    require(len(calls) == 1 and calls[0]["id"] and calls[0]["function"]["name"] == "memory_store",
            "Writer must issue exactly one memory_store call")
    try:
        arguments = read_json(calls[0]["function"]["arguments"])
    except ValueError as error:
        raise ContractError("Invalid JSON in writer memory_store arguments") from error
    require(isinstance(arguments, dict) and not arguments.keys() - {"title", "body", "id", "expected_version"}
            and arguments.get("id") is None and arguments.get("expected_version") is None
            and all(isinstance(arguments.get(k), str) and arguments[k].strip() for k in ("title", "body")),
            "Writer must store a new item with a nonempty title and body")
    lines = arguments["body"].splitlines()
    outcome = OUTCOME_LINES["success" if success else "failure"]
    require(lines[0] == outcome and any(line.strip() for line in lines[1:]),
            "Memory body must start with the supplied task outcome on its own line followed by the memory")
    return calls[0]["id"], arguments["title"], arguments["body"]


def write_one(task_data, form, protocol, call):
    """Run one isolated, required store. The caller records provider receipts and schedules any retries."""
    require(protocol["id"] == "bfcl-five-forms-45-01" and form in protocol["forms"] and form in FORMS,
            "Unregistered BFCL writer form")
    wire = _writer_wire(task_data, form)
    request_hash = digest(canonical(wire))
    require(request_hash == task_data["writer_input_sha256"][form], "Prepared BFCL writer request changed")
    raw = call(wire)
    call_id, title, body = _stored_item(raw, task_data["source_success"])
    response_hash = digest(canonical(raw))
    writer = run_key(protocol["id"], task_data["source_run"], form, request_hash, response_hash, call_id)
    return dict(task=task_data["task"], form=form, source_run=task_data["source_run"],
                source_success=task_data["source_success"], source_seal=task_data["source_seal"],
                public_context_sha256=task_data["public_context_sha256"], writer_run=writer,
                writer_request_sha256=request_hash, writer_response_sha256=response_hash,
                tool_call_id=call_id, title=title, body=body,
                item_id="m_" + digest(canonical([writer, "item"]))[:32],
                version_id="v_" + digest(canonical([writer, "version"]))[:32])
