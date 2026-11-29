"""One fresh, single-decision BFCL reader over the registered native opening."""

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import ContractError, MemoryFault, canonical, digest, read_json
from agent_memory_eval.memory.context import snapshot_message
from agent_memory_eval.memory.service import MemoryService
from agent_memory_eval.memory.writing import writer_reply_error
from agent_memory_eval.models import assistant_message
from agent_memory_eval.recording.provenance import public_assistant_message
from agent_memory_eval.runner.bfcl_relevance import grade_reply, normalized_first, read_tools


READS = ("memory_list", "memory_get")


def _assigned_notes(task_data, arm, memories, protocol):
    task, pool = task_data["task"], task_data["pool"]
    require(task_data["category"] in {"live_relevance", "irrelevance"} and type(task_data["source_success"]) is bool
            and arm in protocol["arms"] and len(pool) == len(set(pool)) == protocol["candidate_count"] == 3
            and task in pool, "Invalid registered BFCL reader assignment")
    select = arm == "select"
    form = protocol["selection_form"] if select else arm
    require(form in protocol["forms"] and (not select or form == "free"), "Invalid BFCL memory representation")
    notes = {}
    versions = set()
    for source in pool if select else [task]:
        note = memories[source][form]
        require(note["task"] == source and note["form"] == form and type(note["source_success"]) is bool
                and (source != task or (note["source_success"] is task_data["source_success"]
                                        and note["source_run"] == task_data.get("source_run", note["source_run"])))
                and all(isinstance(note[k], str) and note[k].strip()
                        for k in ("item_id", "version_id", "source_run", "title", "body"))
                and note["item_id"] not in notes and note["version_id"] not in versions,
                "Reader memory differs from its assigned source, form or version")
        notes[note["item_id"]] = note
        versions.add(note["version_id"])
    return notes


def _public_item(note):
    return dict(id=note["item_id"], version=note["version_id"], title=note["title"], body=note["body"])


def _opening(original, protocol, select, items):
    messages = original["messages"]
    require(messages and messages[-1]["role"] == "user" and len(messages) >= 2
            and all(m["role"] == "system" for m in messages[:-1])
            and original.get("tool_choice", "auto") == "auto",
            "BFCL reader requires the fresh, unconstrained native business opening")
    cfg = dict(worker_instruction=messages[0]["content"], read_page_size=3, advertise_list_limit=True,
               read_tool_descriptions=protocol["lookup_tools"],
               memory_notice_by_delivery=dict(on_demand="", preload=protocol["preload_notice"]))
    require(set(cfg["read_tool_descriptions"]) == set(READS), "Incomplete registered BFCL lookup descriptions")
    wire = deepcopy(original)
    if select:
        wire["tools"].extend(read_tools(cfg))
    else:
        wire["messages"][0]["content"] += "\n" + protocol["preload_notice"]
        wire["messages"].insert(len(messages) - 1, snapshot_message(items))
    return wire, cfg


class _Catalog:
    """Use the standard read-only memory API, with the sealed versions held in this session."""

    def __init__(self, items, session):
        self.session = session
        blobs = {item["version"]: item for item in items}
        self.service = MemoryService(SimpleNamespace(blobs=blobs))
        self.state = dict(versions={v: v for v in blobs}, cursors={})
        heads = {item["id"]: item["version"] for item in items}
        self.bank = dict(policy=dict(same_episode_read=False, page_size=len(items)),
                         start_heads=heads, start_order=list(heads))

    def read(self, name, arguments):
        try:
            if name not in READS:
                raise MemoryFault("POLICY_DENIED")
            try:
                args = read_json(arguments.encode())
                canonical(args)  # Reject non-finite JSON numbers, too.
            except (ValueError, UnicodeError):
                raise MemoryFault("INVALID_ARGUMENT") from None
            value = self.service._read(self.state, self.session, self.bank, name, args)
            if cursor := value.get("next_cursor"):
                # The same recorded call must reconstruct its original opaque pagination handle.
                page = self.state["cursors"].pop(cursor)
                cursor = "cursor_" + digest(canonical(page))[:32]
                self.state["cursors"][cursor] = page
                value["next_cursor"] = cursor
            return value
        except MemoryFault as exc:
            return dict(status="error", error=dict(code=exc.code))


def _fields(value, origin, notes):
    """Recover source bindings by exact immutable ID, version and verbatim fields."""
    if origin == "snapshot":
        require(set(value) == {"items"} and len(value["items"]) == 1, "Invalid one-note BFCL preload")
        returned = value["items"]
    elif value["status"] == "error":
        require(set(value) == {"status", "error"}, "Unexpected content in a denied memory response")
        return []
    elif origin == "memory_list":
        require(set(value) == {"status", "items", "next_cursor"}, "Unexpected BFCL list fields")
        returned = value["items"]
    else:
        require(origin == "memory_get" and set(value) == {"status", "item"}, "Unexpected BFCL get fields")
        returned = [value["item"]]
    fields = ["title"] if origin == "memory_list" else ["title", "body"]
    bindings = []
    for item in returned:
        note = notes.get(item["id"])
        require(note is not None and item == dict(id=note["item_id"], version=note["version_id"],
                                                  **{f: note[f] for f in fields}),
                "Memory input does not match its sealed version")
        bindings.append(dict(source=note["task"], item_id=item["id"], version_id=item["version"], fields=fields))
    return bindings


def _verify_input(wire, original, opening_size, mode, cfg, items, notes, origins):
    opening = dict(wire, messages=wire["messages"][:opening_size])
    require(normalized_first(opening, cfg, mode, items) == original,
            "Submitted BFCL native messages, business tools or generation controls changed")
    require({i for i, msg in enumerate(wire["messages"]) if msg["role"] == "tool"}
            == {i for i, (origin, _) in origins.items() if origin != "snapshot"},
            "Unbound tool response in BFCL reader input")
    fields = []
    for position, (origin, call_id) in origins.items():
        message = wire["messages"][position]
        if origin == "snapshot":
            require(message == snapshot_message(items), "Different automatic memory in the submitted wire")
        else:
            require(message["role"] == "tool" and message["tool_call_id"] == call_id, "Unbound BFCL private result")
        value = read_json(message["content"].encode())
        for binding in _fields(value, origin, notes):
            fields.append(dict(binding, origin=origin, message_index=position))
    return fields


def _usage(response):
    usage = response.get("usage") if isinstance(response, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    prompt, completion = usage.get("prompt_tokens_details"), usage.get("completion_tokens_details")
    prompt = prompt if isinstance(prompt, dict) else {}
    completion = completion if isinstance(completion, dict) else {}
    counts = dict(input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                  total_tokens=usage.get("total_tokens"), cached_input_tokens=prompt.get("cached_tokens"),
                  cache_write_tokens=prompt.get("cache_write_tokens"), reasoning_tokens=completion.get("reasoning_tokens"))
    values = {k: v if type(v) is int and v >= 0 else None for k, v in counts.items()}
    try:
        cost = Decimal(str(usage.get("cost")))
        values["cost_usd"] = str(cost) if cost.is_finite() and cost >= 0 else None
    except InvalidOperation:
        values["cost_usd"] = None
    return values


def _total_usage(requests):
    rows = [r["usage"] for r in requests]
    totals = {}
    for key in rows[0]:
        values = [row[key] for row in rows]
        if None in values:
            totals[key] = None
        elif key == "cost_usd":
            totals[key] = str(sum(map(Decimal, values)))
        else:
            totals[key] = sum(values)
    return totals


def _sources(bindings, field):
    return list(dict.fromkeys(b["source"] for b in bindings if field in b["fields"]))


def read_one(task_data, arm, memories, protocol, call, is_empty):
    """Run one reader. The caller persists each wire/response and owns transport exceptions and retries."""
    notes = _assigned_notes(task_data, arm, memories, protocol)
    select = arm == "select"
    require(protocol["max_private_rounds"] == 4 and protocol["reserved_final_decision"] is True,
            "Expected four private rounds and a reserved BFCL business decision")
    original = task_data["first_wire"]
    opening_hash = digest(canonical(original))
    require(opening_hash == task_data.get("first_worker_request_sha256", opening_hash),
            "BFCL source opening does not match its recorded request")
    items = [_public_item(note) for note in notes.values()]
    opening, cfg = _opening(original, protocol, select, items)
    native_names = {tool["function"]["name"] for tool in original["tools"]}
    require(not native_names.intersection((*READS, "memory_store")), "Collision with private BFCL tools")
    session = "s_" + digest(canonical([protocol["id"], task_data["task"], arm, getattr(call, "attempt", 1)]))[:32]
    require(session != task_data.get("source_session"), "BFCL reader reused the source session")
    catalog = _Catalog(items, session)
    history, requests, attempts, returned = [], [], [], []
    origins = {} if select else {len(opening["messages"]) - 2: ("snapshot", None)}
    business_names = []
    grade = decision = first_selected = None
    status, reason = "technical_missing", None
    observed_calls_complete = True
    private_limit = protocol["max_private_rounds"] if select else 0
    for turn in range(private_limit + 1):
        available = turn < private_limit
        mode = ("on_demand" if available else None) if select else "preload"
        wire = deepcopy(opening)
        wire["messages"].extend(deepcopy(history))
        if select and not available:
            wire["tools"] = deepcopy(original["tools"])
        fields = _verify_input(wire, original, len(opening["messages"]), mode, cfg, items, notes, origins)
        record = dict(request=turn + 1, wire_sha256=digest(canonical(wire)), private_tools=available,
                      input_fields=fields)
        raw = call(wire)
        record["usage"] = _usage(raw)
        requests.append(record)
        try:
            message = public_assistant_message(assistant_message(raw))
            reason = writer_reply_error(raw, require_finish_reason=True)
            record["finish_reason"] = raw["choices"][0].get("finish_reason")
            if reason:
                observed_calls_complete = False
                break
        except ContractError:
            reason = "invalid_provider_response"
            observed_calls_complete = False
            break
        calls = message.get("tool_calls") or []
        ids = [c["id"] for c in calls]
        names = [c["function"]["name"] for c in calls]
        if any(not name for name in names) or not all(ids) or len(ids) != len(set(ids)):
            reason = "invalid_provider_tool_batch"
            observed_calls_complete = False
            break
        private = [c for c in calls if c["function"]["name"] not in native_names
                   and c["function"]["name"].startswith("memory_")]
        business = [n for n in names if n in native_names or not n.startswith("memory_")]
        business_names.extend(business)
        record["business_calls"] = business
        batch = [dict(request=turn + 1, call_id=c["id"], name=c["function"]["name"], status="not_dispatched")
                 for c in private]
        attempts.extend(batch)
        if private and business:
            status, reason = "policy_missing", "mixed_private_business_response"
            break
        if not private:
            try:
                grade = grade_reply(message, task_data["category"], is_empty, original["tools"])
                canonical(grade)
            except (ValueError, TypeError):
                grade = None
                status, reason = "policy_missing", "malformed_business_call"
                break
            decision = record
            status, reason = "graded", "business_decision"
            break
        if not available:
            status, reason = "policy_missing", "unavailable_memory_tool"
            break
        history.append(message)
        for tool, attempt in zip(private, batch, strict=True):
            name = attempt["name"]
            value = catalog.read(name, tool["function"]["arguments"])
            bindings = _fields(value, name, notes)
            attempt.update(status=value["status"], error=value.get("error", {}).get("code"), returned_fields=bindings)
            if name == "memory_get" and bindings and first_selected is None:
                first_selected = bindings[0]
            returned.extend(bindings)
            position = len(opening["messages"]) + len(history)
            origins[position] = (name, tool["id"])
            history.append(dict(role="tool", tool_call_id=tool["id"], content=canonical(value).decode()))

    prior = decision["input_fields"] if decision is not None else []
    bodies = _sources(prior, "body")
    usage = _total_usage(requests)
    return dict(task=task_data["task"], category=task_data["category"], arm=arm, session_id=session,
                source_success=task_data["source_success"], success=grade["valid"] if grade is not None else None,
                status=status, termination_reason=reason, missing_reason=reason if grade is None else None,
                official_components=grade, decision_request=decision["request"] if decision else None,
                first_selected_source=first_selected["source"] if first_selected else None,
                first_selected_item_id=first_selected["item_id"] if first_selected else None,
                first_selected_version_id=first_selected["version_id"] if first_selected else None,
                returned_title_sources=_sources(returned, "title"), returned_body_sources=_sources(returned, "body"),
                title_sources_before_decision=_sources(prior, "title"), body_sources_before_decision=bodies,
                selection_compliant=bool(bodies) if decision is not None and select else None,
                business_calls=len(business_names), business_call_names=business_names,
                memory_list_calls=sum(a["name"] == "memory_list" for a in attempts),
                memory_get_calls=sum(a["name"] == "memory_get" for a in attempts),
                observed_calls_complete=observed_calls_complete, read_attempts=attempts, requests=len(requests),
                request_evidence=requests, usage=usage, usage_by_role={"worker": dict(usage, requests=len(requests))})
