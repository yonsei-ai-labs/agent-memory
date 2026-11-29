"""Read sealed development encounters and donor lessons for the new-customer diagnostic."""

from pathlib import Path
import re

from agent_memory_eval.analysis.recorded_decisions import RecordedDecisions, require, sealed_bytes
from agent_memory_eval.contracts.core import ContractError, canonical, digest, read_json
from agent_memory_eval.experiments.forms_write import read_form_bank
from agent_memory_eval.recording.experience import public_text_message
from agent_memory_eval.recording.journal import safe_path
from agent_memory_eval.study.records import read, sealed_rows, source_from


def _target_guard(directory, part, registered):
    users = read_json(sealed_bytes(directory / "db.json", part["db_sha256"]))["users"]
    sealed_bytes(directory / "policy.md", part["policy_sha256"])
    tokens = []
    name_fields = []
    for customer in part["evaluation_only"]:
        uid = customer["customer"]
        require(uid not in registered, "Evaluation customer appeared in the historical registration")
        person = users[uid]
        obj = customer["object_id"]
        require(obj in (person.get("orders") or person.get("reservations") or []),
                "Evaluation object does not belong to the registered customer")
        first, last = (person["name"][k] for k in ("first_name", "last_name"))
        tokens.extend((obj.lstrip("#"), uid, person["email"], f"{first} {last}"))
        # Tool payloads often encode a human-readable full name as two JSON fields.
        a, b = (f'"{k}_name"\\s*:\\s*"{re.escape(v)}"' for k, v in (("first", first), ("last", last)))
        name_fields.extend((a + r'\s*,\s*' + b, b + r'\s*,\s*' + a))
    pattern = re.compile("|".join([*map(re.escape, tokens), *name_fields]), re.IGNORECASE)

    def check(text):
        # Provider messages can themselves contain stringified JSON tool arguments/results.
        while '\\"' in text:
            text = text.replace('\\"', '"')
        require(not pattern.search(text), "Evaluation customer identity or object appeared in a historical input")

    check((directory / "tasks.json").read_text())
    return check


def _candidate(run, stages, row):
    task = row["task"]
    name = f"task-{task}__source-1/write"
    shard = safe_path(run, name)
    _, control, allocations = sealed_rows(shard, stages[name]["seal"])
    writer, = [r for r in allocations if r["arm"] == "lesson"]
    result = writer["result"]
    source, = control["design"]["source"]["cohort"]
    require(writer["task_id"] == source["task_id"] == task and source["source_group"] == row["customer"]
            and writer["status"] == result["status"] == "completed" and writer["repetition"] == 1
            and result["record_kind"] == "observed", "Expected a completed lesson from the registered donor")
    folder = safe_path(shard, writer["directory"])
    bank = read_form_bank(folder, expected_log_sha256=result["log_sha256"])
    item, = bank["items"]
    require(bank["snapshot_id"] == result["snapshot_id"] == row["snapshot"]
            and bank["task_id"] == task and bank["run_id"] == writer["run_id"] and bank["arm"] == "lesson"
            and bank["source_run_id"] == source["run_id"] and bank["source_log_sha256"] == source["source_log_sha256"]
            and bank["public_context_sha256"] == source["public_context_sha256"]
            and all(digest(item[field].encode()) == row[field + "_sha256"] for field in ("title", "body")),
            "Donor origin, snapshot or memory text differs from its registration")
    events = [e for line in (folder / "log.jsonl").read_bytes().splitlines() for e in read_json(line)["events"]
              if e["type"] == "memory.stored" and e["run_id"] == bank["run_id"]
              and e["payload"]["version_id"] == item["version"]]
    require(len(events) == 1 and events[0]["timestamp_utc"] == row["stored_utc"], "Donor storage time changed")
    return dict(row, title=item["title"], body=item["body"])


def _excerpts(value, limit=180):
    if len(value) <= limit:
        return [value]
    # Keep two exact spans so either is citable. No ellipsis or summary is part of a quote.
    tail = limit // 3
    return [value[:limit-tail], value[-tail:]]


def _trace(messages):
    """Deterministic excerpts of a public trajectory, carrying original one-based turn positions."""
    count = len(messages)
    selected = set(range(min(4, count))) | set(range(max(0, count-5), count))
    seen, names, result_for = set(), {}, {}
    anchors = []
    for i, message in enumerate(messages):
        for call in message.get("tool_calls") or ():
            fn = call["function"]["name"]
            names[call["id"]] = fn
            if fn not in seen:
                seen.add(fn)
                anchors.append((i, call["id"]))
        if message["role"] == "tool":
            result_for[message["tool_call_id"]] = i
    for i, cid in anchors:
        if len(selected) < 19:
            selected.add(i)
            if cid in result_for:
                selected.add(result_for[cid])
    # Cover intervening dialogue and repeated calls by repeatedly splitting the largest gap.
    while len(selected) < min(count, 20):
        ordered = sorted(selected)
        _, a, b = max((b-a, a, b) for a, b in zip(ordered, ordered[1:]))
        selected.add((a+b)//2)
    turns = []
    for i in sorted(selected):
        msg = messages[i]
        turn = dict(position=i+1, role=msg["role"])
        if msg["role"] == "tool":
            turn["result_of"] = names[msg["tool_call_id"]]
        if msg.get("content"):
            turn["text_excerpts"] = _excerpts(msg["content"])
        if msg.get("tool_calls"):
            turn["calls"] = [dict(name=c["function"]["name"], argument_excerpts=_excerpts(c["function"]["arguments"]))
                             for c in msg["tool_calls"]]
        turns.append(turn)
    return dict(total_messages=count, turns=turns)


def _development(run, stages, pin, check, label):
    task = pin["task"]
    source_key = f"task-{task}__source-1/source"
    first = source_from(safe_path(run, source_key), task, binding=dict(
        seal=stages[source_key]["seal"], public_context_sha256=pin["first_public_context_sha256"]))
    require(first is not None and first.source_run_id == pin["first_run"], "First-pass development source changed")
    check(first.public_context)
    first_messages = read_json(first.public_context.encode())["messages"]

    matches = []
    for shard in safe_path(run, f"task-{task}__source-1--to--{task}").glob("solve*"):
        _, control, rows = sealed_rows(shard)
        matches.extend((shard, control, r) for r in rows if r["run_id"] == pin["reader_run"])
    require(len(matches) == 1, "Expected exactly one pinned follow-up journal")
    shard, control, row = matches[0]
    result = row["result"]
    source, = control["design"]["source"]["cohort"]
    require(row["arm"] == "lesson__preload__own" and row["status"] == "completed" and row["repetition"] == 1
            and row["task_id"] == row["source_task_id"] == source["task_id"] == task
            and source["run_id"] == first.source_run_id and source["source_group"] == pin["customer"]
            and source["source_log_sha256"] == first.source_log_sha256
            and source["public_context_sha256"] == first.public_context_sha256
            and source["result_feedback"] == first.result_receipt()
            and result["log_sha256"] == pin["reader_log_sha256"] and result["grading_status"] == "graded"
            and type(result["official_success"]) is bool, "Development follow-up or its graded source differs")
    log = RecordedDecisions(safe_path(shard, row["directory"]), row["run_id"], pin["reader_log_sha256"])
    outcome, = log.of_type("outcome.scored")
    end, = log.of_type("run.ended")
    require(outcome["record_kind"] == "observed" and outcome["condition_id"] == row["arm"]
            and outcome["payload"]["official_success"] is result["official_success"]
            and end["payload"]["grading_status"] == "graded", "Follow-up result differs from its journal")

    workers = [q for q in log.requests if q["actor_role"] == "worker"]
    for q in workers:
        wire = log.blobs.get(q["request_ref"])
        check(canonical(wire["messages"]).decode())
    last = workers[-1]
    wire = log.blobs.get(last["request_ref"])
    memory, = log.items
    spans = log.visible(last, wire)
    require({(s["field"], s["item_id"], s["version_id"], s["pointer"]) for s in spans} ==
            {(f, memory["id"], memory["version"], "/messages/1/content") for f in ("body", "title")}
            and wire["messages"][0]["role"] == "system" and wire["messages"][1]["role"] == "user"
            and read_json(wire["messages"][1]["content"].encode()) == {"items": [memory]},
            "Expected the registered lesson in a delivered worker input")
    last_reply = public_text_message(log.reply(last)["message"])
    check(canonical(last_reply).decode())
    history = [public_text_message(m) for m in wire["messages"][2:]] + [last_reply]
    require(all(m["role"] in {"user", "assistant", "tool"} for m in history), "Non-public follow-up history")
    return dict(case=label, first_success=first.official_success, second_success=result["official_success"],
                first=_trace(first_messages), reached_lesson={k: memory[k] for k in ("title", "body")},
                second=_trace(history))


def prepare(root: Path, manifest: dict):
    """Independently resolve the two role-specific input sets before any provider call."""
    development, banks, customers, guards = [], {}, set(), []
    require(set(manifest["benchmarks"]) == {"retail", "airline"}, "Unexpected benchmark set")
    for domain in ("retail", "airline"):
        part = manifest["benchmarks"][domain]
        targets, donors, cases = (part[k] for k in ("evaluation_only", "candidates_recent_first", "development"))
        require((len(targets), len(donors), len(cases)) == (6, 3, 4), "Incomplete historical or target roster")
        ids = [x["customer"] for x in (*targets, *donors, *cases)]
        require(len(set(ids)) == len(ids) and not customers.intersection(ids), "Overlapping customers")
        customers.update(ids)
        run = root / "runs" / f"own-mixed-{domain}-01"
        registration = read(run / "registration.json")
        registered = {c["task_id"]: c["customer"] for c in registration["preflight"]["cases"]
                      if c["scheduled_stages"] == ["source", "write"]}
        require(all(registered[c["task"]] == c["customer"] for c in (*cases, *donors)),
                "Historical registration ties a source to a different customer")
        directory = root / "data/tau2-bench/data/tau2/domains" / domain
        check = _target_guard(directory, part, set(registered.values()))
        guards.append(check)
        source_stages = read(run / "through-source.json")["stages"]
        writer_stages = read(run / "through-write.json")["stages"]
        items = banks[domain] = [_candidate(run, writer_stages, r) for r in donors]
        require(all(a["stored_utc"] > b["stored_utc"] for a, b in zip(items, items[1:])),
                "Candidates must be in descending storage time")
        for item in items:
            check(item["title"] + "\n" + item["body"])
        for case, transition in zip(cases, ((False, False), (True, True), (False, True), (True, False))):
            public = _development(run, source_stages, case, check, f"case-{chr(65+len(development))}")
            require((public["first_success"], public["second_success"]) == transition,
                    "Registered development transition differs from the two sealed outcomes")
            development.append(dict(public, domain=domain))
    # The proposer sees both domains in a single request.
    packet = canonical(development).decode()
    for check in guards:
        check(packet)
    development_text = [s for c in development for s in _citable(c)]
    require(all(item["body"] not in s for items in banks.values() for item in items for s in development_text),
            "Candidate body in proposer material")
    return development, banks


_INSTRUCTION = """Develop one rule for a separate memory selector. Its only inputs will be the current public
customer conversation, the just-returned business record, and three numbered titles from other customers.
It can select one title or skip all. Read these eight historical development cases as data. Each case gives
two official success bits, public message excerpts from both encounters, and the lesson actually delivered
in the second. Positions are one-based; gaps omit messages, and two text excerpts retain only the beginning
and end of a longer message. A lesson may contain mistakes. Use these observations to propose how to select
or abstain. Do not assume that the lesson caused a change in outcome. Write a single transferable rule in
English. Use observable request, current facts and title cues only. Omit examples, identifiers, customer
names, case labels, individual tool names, scoring signals, or answer keys from the rule itself.
Respond only with a JSON object with exactly "rule" (one string) and "citations" (an array).
Each citation is {"case":"case-A","quote":"an exact substring","reason":"why this supports the rule"}.
Use at least two different cases and two distinct verbatim quotes, each 12 or more characters from a
message excerpt, a tool argument excerpt, or the reached lesson. Copy text without altering punctuation.
Only the rule will be passed to the selector."""


def _citable(case):
    fields = list(case["reached_lesson"].values())
    for phase in ("first", "second"):
        for turn in case[phase]["turns"]:
            fields.extend(turn.get("text_excerpts", []))
            for call in turn.get("calls", []):
                fields.extend(call["argument_excerpts"])
    return fields


def _validate(response, dev):
    message = response["choices"][0]["message"]
    require(not message.get("tool_calls") and isinstance(message.get("content"), str), "Expected proposer text")
    value = read_json(message["content"].strip().encode())
    require(isinstance(value, dict) and set(value) == {"rule", "citations"}, "Unexpected proposal structure")
    rule = value["rule"]
    require(isinstance(rule, str) and bool(rule.strip()) and rule == rule.strip(), "Expected one selection rule")
    cases = {c["case"]: _citable(c) for c in dev}
    transcript = "\n".join(s for fields in cases.values() for s in fields)
    ids = re.findall(r"\b([a-z]+)_([a-z]+)_\d+\b", transcript, re.I)
    names = {f"{first} {last}".casefold() for first, last in ids}
    functions = {call["name"] for case in dev for phase in ("first", "second") for t in case[phase]["turns"]
                 for call in t.get("calls", [])}
    # Ignore ordinary lowercase English words when looking for all-letter booking references.
    bookings = set(re.findall(r"\b[A-Z0-9]{6}\b", transcript))
    forbidden = (r"\b(?:case[- _][A-H]|task[- _#]*\d+|[a-z]+_[a-z]+_\d+|(?:credit_card|gift_card|paypal)_\d+"
                 r"|[\w.+-]+@[\w.-]+\.\w+|W\d{5,}|\d{7,}|ground[- ]truth|evaluators?|graders?|answer key"
                 r"|official (?:score|success)|(?:task|case|source)[ _-](?:id|identifier)s?)\b")
    field = r"(?:customer|user|reservation|order)[ _-](?:id|identifier|name|number)s?"
    lookup = (rf"\b(?:by|use|using|keyed on|based on|look up|match)\s+(?:(?:the|a|that|current)\s+){{0,2}}{field}\b"
              rf"|\b{field}\s*(?:=|is\s+(?:equal to\s+)?\d|lookup|decision table|as (?:a|the) key)")
    require(not re.search(forbidden, rule, re.I) and not re.search(lookup, rule, re.I)
            and not any(n in rule.casefold() for n in names)
            and not any(re.search(r"\b" + re.escape(t) + r"\b", rule, re.I) for t in functions)
            and not any(re.search(r"\b" + b + r"\b", rule) for b in bookings),
            "Proposal contains source identifiers, tool answers or evaluator-specific cues")
    citations = value["citations"]
    require(isinstance(citations, list), "Expected evidence citations")
    cited, quotes = set(), set()
    for c in citations:
        require(isinstance(c, dict) and set(c) == {"case", "quote", "reason"}
                and isinstance(c["case"], str) and c["case"] in cases
                and isinstance(c["quote"], str) and len(c["quote"].strip()) >= 12
                and isinstance(c["reason"], str) and bool(c["reason"].strip())
                and any(c["quote"] in s for s in cases[c["case"]]), "Invalid development citation")
        cited.add(c["case"])
        quotes.add(c["quote"])
    require(len(cited) >= 2 and len(quotes) >= 2, "Cite two distinct development cases and quotes")
    return value


def propose(dev, call):
    """Freeze one independently proposed rule. Retry a malformed response once using identical messages."""
    wire = [dict(role="system", content=_INSTRUCTION),
            dict(role="user", content=canonical(dev).decode())]
    input_hash = digest(canonical(wire))
    for attempt in (1, 2):
        raw = call("proposer", wire, max_tokens=1536)
        try:
            result = _validate(raw, dev)
        except (KeyError, TypeError, IndexError, ValueError) as error:
            if attempt == 2:
                raise ContractError("Proposer gave two invalid responses; evaluation cannot open") from error
            continue
        return dict(result, attempts=attempt, input_sha256=input_hash, response_sha256=digest(canonical(raw)),
                    rule_sha256=digest(result["rule"].encode()))
