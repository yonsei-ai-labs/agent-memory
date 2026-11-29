"""Verify a new no-memory episode and its same-task descendants before dispatch."""

from agent_memory_eval.adapters.tau2_task_start import greeting_start, initialized_databases, matched_opening, recorded_task_start
from agent_memory_eval.contracts.connection import provider_route
from agent_memory_eval.contracts.core import canonical, digest, read_json
from agent_memory_eval.experiments.first_pass_match import FirstPassMismatch, wire_verifier
from agent_memory_eval.memory.context import memory_system_suffix, snapshot_message
from agent_memory_eval.recording.experience import _closed_run, _source
from agent_memory_eval.runner.task_start import FORMAT as TASK_START_FORMAT, TaskStart, TaskStartMismatch


def native_control(orch, native, connection, limits, http_seconds, grader):
    """Everything shared by the two conversational roles, before adding memory."""
    control = dict(
        task_sha256=digest(canonical(orch.task.model_dump(mode="json"))),
        config=connection, native=native.model_dump(mode="json"),
        initial_db=orch.environment.get_db_hash(), initial_user_db=orch.environment.get_user_db_hash(),
        systems=dict(worker=orch.agent.system_prompt, user_simulator=orch.user.system_prompt),
        tools=dict(worker=[t.openai_schema for t in orch.agent.tools],
                   user_simulator=[t.openai_schema for t in (orch.user.tools or [])]),
        limits=limits, http_timeout_seconds=http_seconds, grader=grader,
    )
    databases = initialized_databases(orch)
    if databases is not None:
        control["initialized_databases"] = databases
    return control


def role_settings(control):
    settings = {}
    for role, tools in control["tools"].items():
        cfg = control["config"][role]
        settings[role] = dict(model=cfg["model_id"], provider=provider_route(control["config"], role),
                              stream=False, **cfg["parameters"])
        if tools:
            settings[role].update(tools=tools, tool_choice="auto")
    return settings


def opening_hash(orch, customer_settings, utils):
    """Render the registered default greeting from a disposable native environment."""
    if not greeting_start(orch.task.initial_state):
        raise FirstPassMismatch("This comparison requires an original task with empty initial history")
    orch.initialize()
    if orch.to_role.value != "user" or orch.user_state.messages:
        raise FirstPassMismatch("Expected a new customer responding to the native greeting")
    state = orch.user_state.model_copy(deep=True)
    state.messages.append(orch.message)
    messages = utils.to_litellm_messages(state.system_messages + state.flip_roles())
    return digest(canonical(dict(customer_settings, messages=messages)))


def query_descriptions(spec, policy):
    """Only an explicitly registered on-demand arm moves retrieval guidance into the tools."""
    if spec is None or policy.read_mode != "on_demand":
        return None
    return spec.get("query_tool_descriptions")


def verify_trial(journal, ctx, spec, control, policy, instruction, items):
    """The full control is analyst-only. Each role receives its own native messages."""
    first = spec.get("source")
    replay_no_memory = spec.get("target_no_memory_control", False)
    if replay_no_memory and (policy.enabled or first is None or spec.get("donor") is not None
                             or spec.get("task_start_mode") != TASK_START_FORMAT or instruction or items):
        raise FirstPassMismatch("A no-memory target control requires only its registered public opening")
    fingerprint = digest(canonical(control))
    if ((policy.enabled or replay_no_memory) != (first is not None) or fingerprint != spec["native_sha256"]
            or (policy.enabled and digest(instruction.encode()) != spec["instruction_sha256"])):
        raise FirstPassMismatch("Fresh task configuration, memory instruction or assignment changed")
    settings = role_settings(control)
    if first is not None and (
        first["registration_sha256"] != spec.get("source_registration_sha256", spec["registration_sha256"])
        or first["native_sha256"] != fingerprint or first["wire"] != settings
        or first["customer_opening_sha256"] != spec["customer_opening_sha256"]
        or first["public_context_sha256"] != spec["public_context_sha256"]
    ):
        raise FirstPassMismatch("First-pass receipt does not belong to this registered case")
    receipt = dict(registration_sha256=spec["registration_sha256"], native_sha256=fingerprint,
                   source_run_id=first["run_id"] if first else None,
                   source_log_sha256=first["log_sha256"] if first else None,
                   customer_opening_sha256=spec["customer_opening_sha256"])
    if "source_registration_sha256" in spec:
        receipt["source_registration_sha256"] = spec["source_registration_sha256"]
    journal.append([ctx.event("business.transition", dict(origin="matched_trial.native_control",
        control_ref=journal.blobs.put(control), receipt_ref=journal.blobs.put(receipt)))])
    match = dict(control=control, wire=settings, customer_opening_sha256=spec["customer_opening_sha256"])
    page_size = policy.page_size if "other_task_lookup" in spec else (spec.get("cohort") or {}).get("catalog_page_size")
    return wire_verifier(match, policy, instruction, items, read_descriptions=query_descriptions(spec, policy),
                         schema_page_size=page_size)


def bind_task_start(journal, ctx, spec, control, bridge, modules, policy, instruction, items):
    if spec["task_start_mode"] != TASK_START_FORMAT:
        raise TaskStartMismatch("Unsupported matched task start mode")
    source = spec.get("source")
    reference = TaskStart.from_record(source.get("task_start")) if source is not None else None
    verify = bridge.verify_wire

    def record(start):
        journal.append([ctx.event("business.transition", dict(origin="task_start.first_decision",
            task_start_ref=journal.blobs.put(start.record()), source_run_id=source["run_id"] if source else None,
            source_log_sha256=source["log_sha256"] if source else None,
            source_worker_request_id=source["first_worker_request_id"] if source else None))])
        messages = read_json(start.public_input)["messages"]
        if policy.enabled and query_descriptions(spec, policy) is None:
            messages[0]["content"] += memory_system_suffix(policy, instruction)
        if policy.preloads:
            messages.insert(1, snapshot_message(items))

        def verify_first(actor, wire, native_messages):
            verify(actor, wire, native_messages)
            if actor == "worker":
                if canonical(wire["messages"]) != canonical(messages):
                    raise TaskStartMismatch("First worker request differs outside the assigned memory")
                expected = spec.get("expected_first_worker_sha256")
                if expected is not None and digest(canonical(wire)) != expected:
                    raise TaskStartMismatch("First worker dispatch differs from its registered opening and delivery")
                bridge.verify_wire = verify

        bridge.verify_wire = verify_first

    return matched_opening(bridge.orchestrator, modules, control, role_settings(control)["user_simulator"],
                           verify, record, reference=reference)


def source_task_start(control, events, requests, blobs):
    if (len(requests) < 2 or
            [e["payload"]["actor_role"] for e in requests[:2]] != ["user_simulator", "worker"]):
        raise TaskStartMismatch("Expected an original customer opening followed by the first worker request")
    customer, worker = requests[:2]
    replies = [e for e in events if e["type"] == "model.request_finished"
               and e["payload"]["request_id"] == customer["payload"]["request_id"]]
    if (len(replies) != 1 or replies[0]["payload"]["status"] != "response"
            or not customer["event_seq"] < replies[0]["event_seq"] < worker["event_seq"]):
        raise TaskStartMismatch("Source opening has no preceding confirmed customer response")
    answer = blobs.get(replies[0]["payload"]["response_ref"])["choices"][0]["message"]
    return recorded_task_start(control, blobs.get(worker["payload"]["request_ref"]),
                               blobs.get(customer["payload"]["request_ref"]), answer)


def source_receipt(folder, source, case, *, reconstruct_archived_start=False, include_native=False):
    """Accept a fresh measured source only from the registered case's source shard."""
    return _receipt(folder, case, source.task_id, source.source_run_id, source.source_log_sha256,
                    context_sha256=source.public_context_sha256, reconstruct_archived_start=reconstruct_archived_start,
                    include_native=include_native)


def target_opening_receipt(folder, row, case, *, include_native=False):
    """Use only the target's sealed public opening, independently of its eventual grade."""
    return _receipt(folder, case, row["task_id"], row["run_id"], row["result"]["log_sha256"],
                    include_native=include_native)


def _receipt(folder, case, task, run, log_sha256, *, context_sha256=None, reconstruct_archived_start=False,
             include_native=False):
    with _source(folder, log_sha256) as (scan, blobs, _, _):
        events = [e for e in scan["events"].values() if e["run_id"] == run]
        if context_sha256 is None:
            if (case.get("task_start_mode") != TASK_START_FORMAT or
                    sum(e["type"] == "run.ended" for e in events) != 1 or any(e["type"].startswith("memory.") for e in events)):
                raise TaskStartMismatch("Expected a sealed no-memory target with a native opening")
            start = scan["starts"][run]
        else:
            start, _, _ = _closed_run(scan, run)
        controls = [e for e in events if e["payload"].get("origin") == "matched_trial.native_control"]
        requests = [e for e in events if e["type"] == "model.request_started"]
        if (len(controls) != 1 or not requests or controls[0]["event_seq"] >= requests[0]["event_seq"]
                or start["record_kind"] != "observed" or start["condition_id"] != "no_memory"
                or not start["payload"]["fresh_session"] or start["payload"]["bank_id"] is not None
                or start["payload"]["start_snapshot_id"] is not None or start["payload"]["source_run_ids"]):
            raise FirstPassMismatch("Missing prerequest evidence for a fresh no-memory source")
        pay = controls[0]["payload"]
        receipt, control = blobs.get(pay["receipt_ref"]), blobs.get(pay["control_ref"])
        if (receipt["source_run_id"] is not None or receipt["source_log_sha256"] is not None
                or receipt["registration_sha256"] != case["registration_sha256"]
                or receipt["native_sha256"] != case["native_sha256"] or digest(canonical(control)) != case["native_sha256"]
                or control["config"]["benchmark"]["task_id"] != task):
            raise FirstPassMismatch("Source receipt differs from this series or native task")
        settings = {}
        customer_opening = None
        for event in requests:
            role = event["payload"]["actor_role"]
            if role not in ("worker", "user_simulator"):
                continue
            wire = blobs.get(event["payload"]["request_ref"])
            settings.setdefault(role, {k: v for k, v in wire.items() if k != "messages"})
            if role == "user_simulator" and customer_opening is None:
                customer_opening = digest(canonical(wire))
        if (settings != role_settings(control) or customer_opening != case["customer_opening_sha256"]
                or customer_opening != receipt["customer_opening_sha256"]):
            raise FirstPassMismatch("Observed source inputs differ from the registered native environment")
        extra = {}
        if "task_start_mode" in case:
            if case["task_start_mode"] != TASK_START_FORMAT:
                raise TaskStartMismatch("Unknown first-decision source mode")
            start = source_task_start(control, events, requests, blobs)
            saved = [blobs.get(e["payload"]["task_start_ref"]) for e in events
                     if e["payload"].get("origin") == "task_start.first_decision"]
            if saved != [start.record()] and (saved or not reconstruct_archived_start):
                raise TaskStartMismatch("Stored start differs from the observed source worker input")
            extra["task_start"] = start.record()
            extra["first_worker_request_id"] = requests[1]["payload"]["request_id"]
            if context_sha256 is None:
                context_sha256 = digest(start.public_input)
        if include_native:
            state = blobs.get(scan["records"][-1]["state_ref"])
            assignment = state["assignments"][run]
            native_details = dict(control=control, models=blobs.get(assignment["model_routes_ref"]),
                                  first_wire=blobs.get(requests[1]["payload"]["request_ref"]),
                                  session_id=scan["starts"][run]["session_id"])
            if "native_grade_limits" in assignment:
                native_details["judge_model"] = blobs.get(assignment["native_grade_limits"]["model_ref"])
    result = dict(registration_sha256=receipt["registration_sha256"], native_sha256=receipt["native_sha256"],
                customer_opening_sha256=customer_opening, wire=settings, run_id=run,
                log_sha256=log_sha256, public_context_sha256=context_sha256, **extra)
    return (result, native_details) if include_native else result
