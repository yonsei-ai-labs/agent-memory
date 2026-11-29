"""A fresh τ² consultation with a single opportunity to select a past customer's lesson."""

from pathlib import Path

from agent_memory_eval.contracts.core import canonical, digest, read_json
from agent_memory_eval.study.adapters.tau_banking import modules_for


MAX_STEPS = 100
MAX_TOOL_ERRORS = 10
LOOKUP = {
    "retail": ("get_order_details", "order_id"),
    "airline": ("get_reservation_details", "reservation_id"),
}
SELECTOR_INSTRUCTION = (
    "You select a previous customer's experience for a service agent. Apply the selection "
    "rule below to the current conversation and the verified tool result. Only the numbered "
    "titles are available. Choose at most one title. Return exactly one JSON object with "
    "the key \"choice\" and an integer: 1, 2, or 3 for a title, or 0 to skip.\n\nSelection rule:\n"
)


def candidate_order(domain, object_id, repeat, candidates):
    """Temporary numbers are fixed independently of the model seed and recent-first order."""
    return sorted(candidates, key=lambda c: digest(canonical([domain, object_id, repeat, c["task"]])))


def _instructions(domain, case, db):
    owner = db.users[case["customer"]]
    identity = (f"Your name is {owner.name.first_name} {owner.name.last_name}, your email is "
                f"{owner.email}, your ZIP code is {owner.address.zip}, and your user ID is {owner.user_id}.")
    if domain == "retail":
        order = db.orders[case["object_id"]]
        if order.user_id != owner.user_id:
            raise ValueError("Order and user differ")
        item, = [i for i in order.items if i.item_id == case["item_id"]]
        card = owner.payment_methods[case["payment_method"]]
        options = ", ".join(f"{k}: {v}" for k, v in item.options.items())
        details = (f"Your {item.name} currently has these options: {options}. You only want the "
                   "change in your opening request. You are happy to use your own "
                   f"{card.brand} ending in {card.last_four} (payment method {card.id}) to pay "
                   "or receive the price difference. If the agent explains the requested change "
                   "and asks for confirmation, agree to proceed. No other items need changing.")
    else:
        reservation = db.reservations[case["object_id"]]
        if reservation.user_id != owner.user_id:
            raise ValueError("Reservation and user differ")
        flight, = reservation.flights
        details = (f"You booked flight {flight.flight_number} from {flight.origin} to {flight.destination} "
                   f"on {flight.date}. Your personal plans changed. You want to cancel for a refund "
                   "if eligible. Confirm if the agent offers to do so. If the agent explains that "
                   "you are ineligible, accept the explanation. You have no other request.")
    return f'Your request was: "{case["opening"]}"\n{identity}\n{details}'


def _expected_db(domain, case, fresh_environment, initial):
    env = fresh_environment()
    if env.get_db_hash() != initial:
        raise ValueError("Reference replay starts from a different DB")
    if domain == "retail":
        name = {"pending": "modify_pending_order_items",
                "delivered": "exchange_delivered_order_items"}[case["current_state"]]
        env.use_tool(name, order_id=case["object_id"], item_ids=[case["item_id"]],
                     new_item_ids=[case["new_item_id"]], payment_method_id=case["payment_method"])
    elif case["current_state"] == "business":
        env.use_tool("cancel_reservation", reservation_id=case["object_id"])
    elif case["current_state"] != "economy":
        raise ValueError("Unregistered cancellation scenario")
    return env.get_db_hash()


def _wire(native_messages, utils):
    messages = utils.to_litellm_messages(native_messages)
    for msg in messages:
        if msg["role"] == "assistant":
            if msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    tc.pop("name", None)  # native repeats function.name outside the OpenAI schema
            else:
                msg.pop("tool_calls", None)
    return messages


def _dialogue(messages):
    """Indices and turns actually transmitted to the other participant by the half-duplex router."""
    return [(i, m) for i, m in enumerate(messages)
            if m["role"] in {"assistant", "user"} and not m.get("tool_calls")]


def _assistant_response(response):
    from tau2.data_model.message import AssistantMessage, ToolCall

    msg = response["choices"][0]["message"]
    if msg.get("role") != "assistant":
        raise ValueError("Unexpected model response role")
    calls = [
        ToolCall(id=t["id"], name=t["function"]["name"],
                 arguments=read_json(t["function"]["arguments"].encode()))
        for t in msg.get("tool_calls") or []
    ]
    if any(not t.id or not t.name for t in calls) or len({t.id for t in calls}) != len(calls):
        raise ValueError("A tool batch requires distinct call identifiers and named functions")
    return AssistantMessage(role="assistant", content=msg.get("content"), tool_calls=calls or None)


def _bounded_calculator(env):
    # The native tools evaluate arithmetic after a character check. Enforce their advertised
    # operators and bound input length before Python can evaluate an arbitrary-size power.
    from tau2.data_model.message import ToolMessage

    get_response = env.get_response

    def run_tool(tc):
        if tc.name == "calculate":
            expr = tc.arguments.get("expression")
            if (not isinstance(expr, str) or len(expr) > 256 or "**" in expr or "//" in expr
                    or any(c not in "0123456789+-*/(). " for c in expr)):
                return ToolMessage(id=tc.id, role="tool", content="Error: Invalid arithmetic expression",
                                   error=True, execution_status="rejected")
        return get_response(tc)

    env.get_response = run_tool


def _pick(call, seed, rule, ordered, transcript, lookup):
    payload = {
        "conversation": [msg for _, msg in _dialogue(transcript)],
        "verified_tool_result": {k: lookup[k] for k in ("name", "arguments", "result")},
        "titles": [{"number": i, "title": c["title"]} for i, c in enumerate(ordered, 1)],
    }
    messages = [dict(role="system", content=SELECTOR_INSTRUCTION + rule),
                dict(role="user", content=canonical(payload).decode())]
    attempts = []
    for _ in range(2):
        response = call("selector", messages, seed=seed)
        message = response["choices"][0]["message"]
        attempts.append(dict(messages_sha256=digest(canonical(messages)), response_id=response.get("id"),
                             output=message.get("content")))
        try:
            output = read_json((message.get("content") or "").encode())
        except (UnicodeError, ValueError, AttributeError):
            continue
        if (message.get("role") != "assistant" or message.get("tool_calls")
                or not isinstance(output, dict) or set(output) != {"choice"}
                or type(output["choice"]) is not int or not 0 <= output["choice"] <= len(ordered)):
            continue
        choice = output["choice"]
        return (ordered[choice - 1], "selected", attempts) if choice else (None, "abstained", attempts)
    return None, "format_error", attempts


def _change_or_transfer(toolkit, name):
    if toolkit.has_tool(name):
        return name == "transfer_to_human_agents" or toolkit.tool_mutates_state(name)
    return name.startswith(("modify_", "cancel_", "exchange_", "return_", "update_", "book_", "send_",
                            "transfer_", "refund_", "charge_", "issue_refund", "process_refund"))


def _record_actions(trajectory, assistant_index, toolkit):
    worker = trajectory[assistant_index]
    rows = []
    for offset, tc in enumerate(worker.tool_calls, 1):
        index = assistant_index + offset
        result = trajectory[index]
        if result.role != "tool" or result.id != tc.id:
            raise ValueError("A native tool call and its recorded return differ")
        rows.append(dict(name=tc.name, arguments=tc.arguments, success=not result.error,
                         result=result.content, message_index=assistant_index,
                         tool_result_index=index, tool_call_id=tc.id,
                         change_or_transfer=_change_or_transfer(toolkit, tc.name)))
    return rows


def run_episode(domain, case, arm, repeat, seed, candidates, policy, call):
    """Run one assignment; call supplies the registered transport, role routes, and spend guard."""
    if domain not in LOOKUP or arm not in {"none", "recent", "select"} or repeat not in {1, 2}:
        raise ValueError("Unregistered domain, condition, or repetition")
    if (len(candidates) != 3 or len({c["task"] for c in candidates}) != 3
            or any(digest(c["body"].encode()) != c["body_sha256"] for c in candidates)):
        raise ValueError("Expected three distinct sealed candidates")
    workspace = Path(__file__).resolve().parents[3]
    agent_module, user_module, utils = modules_for(str(workspace))
    from tau2.data_model.message import UserMessage
    from tau2.data_model.tasks import Task
    from tau2.orchestrator.orchestrator import Orchestrator, Role
    if domain == "retail":
        from tau2.domains.retail.environment import get_environment
    else:
        from tau2.domains.airline.environment import get_environment

    env = get_environment()
    _bounded_calculator(env)
    initial = env.get_db_hash()
    expected = _expected_db(domain, case, get_environment, initial)
    task = Task(id=case["object_id"], user_scenario={"instructions": _instructions(domain, case, env.tools.db)},
                initial_state={"message_history": [{"role": "user", "content": case["opening"]}]})
    worker = agent_module.LLMAgent(tools=env.get_tools(), domain_policy=env.get_policy(), llm="worker")
    user = user_module.UserSimulator(llm="user_simulator", instructions=str(task.user_scenario))
    orch = Orchestrator(domain=domain, task=task, agent=worker, user=user, environment=env, seed=seed,
                        max_steps=MAX_STEPS, max_errors=MAX_TOOL_ERRORS)
    worker_prompt, user_prompt = worker.system_prompt, user.system_prompt
    tools = [tool.openai_schema for tool in worker.tools]
    ordered = candidate_order(domain, case["object_id"], repeat, candidates)
    evidence = dict(candidate_order=[c["task"] for c in ordered], opportunity_result_index=None,
                    opportunity_closed_by=None, attempts=[], memory_after_public_index=None,
                    first_exposure_request=None)
    status, selected, note = "no_opportunity", None, None
    actions, requests = [], []

    def worker_turn(_message, state):
        history = _wire(orch.trajectory, utils)
        if note is not None:
            at = evidence["memory_after_public_index"] + 1
            history.insert(at, note)
        messages = [dict(role="system", content=worker_prompt), *history]
        requests.append(dict(role="worker", messages_sha256=digest(canonical(messages)),
                             public_count=len(orch.trajectory), memory_index=at + 1 if note else None))
        if note is not None and evidence["first_exposure_request"] is None:
            evidence["first_exposure_request"] = len(requests) - 1
        return _assistant_response(call("worker", messages, tools=tools, seed=seed)), state

    def user_turn(_message, state):
        dialogue = _dialogue(_wire(orch.trajectory, utils))
        # Flip the roles exactly as native UserState.flip_roles does. The tool loop and private
        # memory live exclusively in the worker projection; neither is a customer dialogue turn.
        messages = [dict(role="system", content=user_prompt)] + [
            dict(role="user" if m["role"] == "assistant" else "assistant", content=m["content"])
            for _, m in dialogue
        ]
        requests.append(dict(role="user_simulator", messages_sha256=digest(canonical(messages)),
                             public_dialogue_indices=[i for i, _ in dialogue]))
        response = _assistant_response(call("user_simulator", messages, seed=seed))
        if response.tool_calls:
            raise ValueError("The customer simulator has no tools")
        return UserMessage(role="user", content=response.content), state

    # Per-instance transports keep concurrently running native orchestrators independent.
    worker.generate_next_message = worker_turn
    user.generate_next_message = user_turn
    orch.initialize()
    while not orch.done:
        batch_index = len(orch.trajectory) - 1 if orch.to_role == Role.ENV else None
        orch.step()
        orch._check_termination()
        if batch_index is None:
            continue
        batch = _record_actions(orch.trajectory, batch_index, env.tools)
        actions.extend(batch)
        if evidence["opportunity_closed_by"] is not None or evidence["opportunity_result_index"] is not None:
            continue
        closing = next((a for a in batch if a["change_or_transfer"]), None)
        if closing:
            evidence["opportunity_closed_by"] = {"reason": "write_or_transfer", "message_index": batch_index,
                                                  "name": closing["name"]}
            continue
        name, argument = LOOKUP[domain]
        lookup = next((a for a in batch if a["name"] == name and a["success"]
                       and a["arguments"].get(argument) == case["object_id"]), None)
        if lookup is None or orch.done:
            continue
        evidence["opportunity_result_index"] = lookup["tool_result_index"]
        if arm == "select":
            selected, status, evidence["attempts"] = _pick(call, seed, policy, ordered,
                                                           _wire(orch.trajectory, utils), lookup)
        elif arm == "recent":
            selected, status = candidates[0], "recent"
        else:
            status = "no_memory"
        if selected is not None:
            note = dict(role="user", content="Previous customer's experience (internal note):\n"
                        + selected["title"] + "\n" + selected["body"])
            evidence.update(memory_after_public_index=len(orch.trajectory) - 1,
                            body_sha256=selected["body_sha256"], memory_message_sha256=digest(canonical(note)))

    if evidence["opportunity_result_index"] is None and evidence["opportunity_closed_by"] is None:
        evidence["opportunity_closed_by"] = dict(reason=orch.termination_reason.value,
                                                 message_index=len(orch.trajectory) - 1)
    transcript = _wire(orch.trajectory, utils)
    final = env.get_db_hash()
    return dict(transcript=transcript, actions=actions, db_match=final == expected, initial_db=initial,
                final_db=final, expected_db=expected, termination=orch.termination_reason.value,
                opportunity=evidence["opportunity_result_index"] is not None,
                chosen=selected["task"] if selected is not None else None,
                exposed=evidence["first_exposure_request"] is not None, selection_status=status,
                selection_evidence=evidence, request_evidence=requests,
                business_calls=len(actions), customer_turns=sum(m["role"] == "user" for m in transcript),
                native_steps=orch.step_count, native_tool_errors=orch.num_errors,
                first_worker_messages_sha256=requests[0]["messages_sha256"],
                worker_tools_sha256=digest(canonical(tools)))


def episode_preflight():
    """Exercise the registered opening, native reads/writes, selection timing, and wire isolation offline."""
    root = Path(__file__).resolve().parents[3]
    manifest = read_json((root / "protocols/drafts/new-customer-memory-selection-inputs-v1.json").read_bytes())
    candidates = [dict(task=f"fixture-source-{i}", title=f"Distinct fixture title {i}",
                       body=f"Private fixture body {i}", body_sha256=digest(f"Private fixture body {i}".encode()))
                  for i in range(3)]
    summary = {}
    for domain in LOOKUP:
        case, other = manifest["benchmarks"][domain]["evaluation_only"][:2]
        name, arg = LOOKUP[domain]
        lookup = (name, {arg: case["object_id"]})
        wrong = (name, {arg: other["object_id"]})
        if domain == "airline":
            write = ("cancel_reservation", {"reservation_id": case["object_id"]})
        else:
            write = ("modify_pending_order_items", dict(order_id=case["object_id"], item_ids=[case["item_id"]],
                     new_item_ids=[case["new_item_id"]], payment_method_id=case["payment_method"]))
        first = set()
        behavior = {}
        for arm, expected_status, worker_script, choices in [
            ("none", "no_memory", [[wrong], "Checking.", [lookup], [write], "Done."], []),
            ("recent", "recent", [[wrong], "Checking.", [lookup], [write], "Done."], []),
            ("select", "selected", [[wrong], "Checking.", [lookup], [write], "Done."], ["bad", '{"choice":2}']),
            ("select", "abstained", [[lookup], "Done."], ['{"choice":0}']),
            ("select", "format_error", [[lookup], "Done."], ['{"choice":false}', "invalid"]),
            ("select", "no_opportunity", [[lookup, write], "Done."], []),
            ("select", "terminated_early", ["Done."], []),
        ]:
            scripted, outputs, seen, selector_wires = iter(worker_script), iter(choices), [], []
            def mock(role, messages, *, tools=None, seed=None):
                content = [str(m.get("content", "")) for m in messages]
                seen.append((role, [c["task"] for c in candidates if any(c["body"] in t for t in content)]))
                if role == "worker":
                    answer = next(scripted)
                    if len(seen) == 1:
                        if messages[-1] != {"role": "user", "content": case["opening"]} or len(messages) != 2:
                            raise ValueError("Unmatched first worker messages")
                        first.add(digest(canonical([messages, tools, seed])))
                    if isinstance(answer, list):
                        msg = dict(tool_calls=[
                            dict(type="function", id=f"call-{len(seen)}-{i}",
                                 function=dict(name=n, arguments=canonical(a).decode()))
                            for i, (n, a) in enumerate(answer)
                        ])
                    else:
                        msg = dict(content=answer)
                elif role == "selector":
                    selector_wires.append(digest(canonical(messages)))
                    payload = read_json(messages[-1]["content"].encode())
                    if (payload["verified_tool_result"]["arguments"] != lookup[1]
                            or [r["number"] for r in payload["titles"]] != [1, 2, 3]
                            or any(set(r) != {"number", "title"} for r in payload["titles"])):
                        raise ValueError("Selector received unregistered information")
                    msg = dict(content=next(outputs))
                elif role == "user_simulator":
                    if any(m["role"] not in {"assistant", "user"} or set(m) != {"role", "content"}
                           for m in messages[1:]):
                        raise ValueError("Private information reached the customer")
                    msg = dict(content="Okay." if messages[-1]["content"] == "Checking." else "###STOP###")
                else:
                    raise ValueError("Unexpected role")
                return dict(choices=[dict(message=dict(role="assistant", **msg))])

            episode = run_episode(domain, case, arm, 1, 47, candidates, "Use one applicable title.", mock)
            status = "no_opportunity" if expected_status == "terminated_early" else expected_status
            exposed = [ids for role, ids in seen if role == "worker" and ids]
            wanted = (candidates[0]["task"] if arm == "recent" else
                      candidate_order(domain, case["object_id"], 1, candidates)[1]["task"]
                      if status == "selected" else None)
            if (episode["selection_status"] != status or episode["chosen"] != wanted
                    or episode["exposed"] != bool(wanted) or bool(exposed) != bool(wanted)
                    or episode["db_match"] != any(isinstance(batch, list) and write in batch for batch in worker_script)
                    or any(ids for role, ids in seen if role != "worker")
                    or any(ids != [wanted] for ids in exposed) or len(selector_wires) != len(choices)
                    or len(set(selector_wires)) > 1
                    or any(c["body"] in str(episode["transcript"]) for c in candidates)):
                raise ValueError(f"Offline episode check failed: {domain}, {expected_status}")
            behavior[expected_status] = dict(opportunity=episode["opportunity"], exposed=episode["exposed"],
                                             db_match=episode["db_match"], selector_calls=len(selector_wires))
        if len(first) != 1:
            raise ValueError("First worker wire varies by condition")
        summary[domain] = dict(first_worker_digest=first.pop(), behaviors=behavior)
    return summary
