"""Official retail and airline consultations with one preloaded note or a three-note catalog."""

from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.connection import provider_route
from agent_memory_eval.contracts.core import MemoryPolicy, canonical, digest, new_id, read_json
from agent_memory_eval.experiments.forms_batch import request_usage
from agent_memory_eval.experiments.forms_solve import run_forms_solve
from agent_memory_eval.experiments.matched_trial import source_receipt
from agent_memory_eval.memory.context import memory_system_suffix, snapshot_message
from agent_memory_eval.memory.preparation import snapshot_items
from agent_memory_eval.memory.service import MemoryService
from agent_memory_eval.memory.tools import memory_tools
from agent_memory_eval.models.openrouter import OpenRouterClient
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.recording.journal import Journal, safe_path
from agent_memory_eval.runner.tau2_baseline import build_baseline_orchestrator, native_config
from agent_memory_eval.study.adapters.tau_banking import modules_for
from agent_memory_eval.study.cohort import pool_sources
from agent_memory_eval.study.lookup_episode import _NoSend, _PreviewClient, _check_models, _model_controls, resolve_models
from agent_memory_eval.study.records import sealed_rows, source_from

__all__ = ["resolve_models", "run_episode"]

PROTOCOL = "protocols/diagnostics/retail-airline-five-forms-01.json"


def _assignment(workspace, reg, task, arm):
    spec = read_json(safe_path(workspace, PROTOCOL).read_bytes())
    bench = spec["benchmarks"][reg["benchmark"]]
    require(spec["id"] == reg["id"] and arm in spec["arms"] and task in reg["tasks"]
            and reg["source_registration"] == bench["source_registration"] and reg["plan_ref"] == bench["plan"]
            and reg["preload_notice"] == spec["preload_notice"]
            and reg["lookup_tools"] == read_json(asset_bytes(workspace, spec["lookup_instruction"])),
            "Reader assignment or wording differs from the registered study")
    select = arm == "select"
    form = spec["selection_form"] if select else arm
    candidates = reg["candidates"][task]
    require(form in spec["forms"] and len(candidates) == len(set(candidates)) == spec["candidate_count"] == 3
            and candidates == pool_sources(read_json(asset_bytes(workspace, reg["plan_ref"])), task)
            and task in candidates and all(t in reg["tasks"] for t in candidates),
            "Expected the original ordered own-plus-two source tasks")
    tasks = candidates if select else [task]
    banks = [reg["banks"][t][form] for t in tasks]
    for t, bank in zip(tasks, banks):
        src = reg["sources"][t]
        require(bank["task_id"] == t and bank["arm"] == form and bank["status"] == "completed"
                and len(bank["items"]) == 1 and bank["source_run_id"] == src["run_id"]
                and bank["source_log_sha256"] == src["log_sha256"]
                and bank["public_context_sha256"] == src["public_context_sha256"]
                and bank["feedback_level"] == "result_only" and bank["result_feedback"]["success"] is src["success"],
                "Reader requires the sealed note from the assigned writer and official first pass")
    delivery = dict(writer=form, read_mode="on_demand" if select else "preload", pool="mixed" if select else "own",
                    source_tasks=tasks, sources_sha256=digest(canonical(banks)))
    if select:
        delivery["tool_descriptions"] = reg["lookup_tools"]
    return banks, delivery


def _opening(workspace, reg, task):
    case, src = reg["cases"][task], reg["sources"][task]
    folder = safe_path(workspace, src["folder"])
    _, ctl, (row,) = sealed_rows(folder, src["seal"])
    result = row["result"]
    directory = safe_path(folder, row["directory"])
    require(case["task_id"] == task and case["domain"] == reg["benchmark"] in {"retail", "airline"}
            and ctl["profile"]["registration_sha256"] == reg["registration_sha256"]
            and ctl["profile"]["case"] == case["task"] and ctl["design"]["stage"] == "source"
            and (row["task_id"], row["arm"], row["run_id"]) == (task, "no_memory", src["run_id"])
            and result["log_sha256"] == src["log_sha256"] and directory == safe_path(workspace, src["journal"]),
            "First pass belongs to another case or registration")
    experience = source_from(folder, task, binding=src)
    require(experience is not None and experience.official_success is src["success"],
            "Sealed no-memory public experience or outcome differs from the writer's source")
    receipt, details = source_receipt(directory, experience, dict(case, registration_sha256=reg["registration_sha256"]),
                                      include_native=True)
    require(digest(canonical(details["first_wire"])) == result["first_worker_request_sha256"]
            == src["first_worker_request_sha256"] and details["session_id"] == result["session_id"],
            "Sealed first worker decision or session changed")
    return case, receipt, details


def _first_wire(original, policy, instruction, items, delivery):
    wire = deepcopy(original)
    if policy.preloads:
        wire["messages"][0]["content"] += memory_system_suffix(policy, instruction)
        wire["messages"].insert(1, snapshot_message(items))
    else:
        wire["tools"].extend(memory_tools(["memory_list", "memory_get"], page_size=policy.page_size,
                                          read_descriptions=delivery["tool_descriptions"]))
    return digest(canonical(wire))


def _catalog_preview(journal, result, items):
    """Exercise the service's public result rendering off the worker trajectory, in the disposable dry run."""
    service = MemoryService(journal)
    state = dict(journal.state, cursors={})
    bank_id = result["bank_id"]
    bank = state["banks"][bank_id]
    page = service._read(state, bank_id, bank, "memory_list", {})
    titles = [{k: item[k] for k in ("id", "version", "title")} for item in items]
    require(page == dict(status="ok", items=titles, next_cursor=None), "The default page must list all three titles")
    for item in items:
        body = service._read(state, bank_id, bank, "memory_get", {"id": item["id"]})
        require(body == dict(status="ok", item=item)
                and len(canonical(page)) + len(canonical(body)) <= bank["policy"]["max_return_bytes"],
                "Every listed item must be readable under its registered return budget")
    return dict(first_page_items=len(titles), first_page_sha256=digest(canonical(page)), next_cursor=page["next_cursor"])


def run_episode(workspace, reg, task, arm, output, guard, *, models=None, judge_model=None, dry_run=False, run_id=None):
    """Restore one native first decision. The caller supplies its sealed registration and spend guard."""
    workspace = Path(workspace).resolve()
    banks, delivery = _assignment(workspace, reg, task, arm)
    case, receipt, source = _opening(workspace, reg, task)
    control = source["control"]
    connection, limits = control["config"], control["limits"]
    if dry_run:
        models, judge_model, guard = source["models"], source.get("judge_model"), _NoSend()
    require(guard is not None and models is not None and set(models) == {"worker", "user_simulator"}
            and (control["grader"] is not None) == (judge_model is not None) == (case["domain"] == "retail"),
            "The registered worker, user and native domain grader are required")
    current = dict(models, grader=judge_model) if judge_model is not None else models
    profile, terms = _model_controls(workspace, reg)
    require(current.keys() == terms.keys(), "Expected every registered model role")
    _check_models(profile, terms, current)
    modules = modules_for(str(workspace))
    from tau2.multilingual.runtime import load_run_language
    from tau2.runner.helpers import select_run_tasks
    native = native_config(connection)
    target, = select_run_tasks(native, load_run_language(native))
    require(target.id == task and digest(canonical(target.evaluation_criteria.model_dump(mode="json")))
            == case["official_criteria_sha256"], "Official task or grading criteria changed")
    orch, native = build_baseline_orchestrator(connection, target.model_dump(mode="json"))
    items = [b["items"][0] for b in banks]
    select = arm == "select"
    page_size = len(items) if select else max(1, limits["read_bank_items"])
    instruction = "" if select else reg["preload_notice"]
    policy = MemoryPolicy(True, "none", False, page_size=page_size, read_mode=delivery["read_mode"],
                          max_items=limits["read_bank_items"], max_payload_bytes=limits["read_bank_payload_bytes"],
                          max_return_bytes=limits["read_bank_return_bytes"])
    expected_wire = _first_wire(source["first_wire"], policy, instruction, items, delivery)
    cohort = dict(sources=reg["candidates"][task])
    if select:
        cohort["catalog_page_size"] = page_size
    trial = dict(registration_sha256=digest(canonical(reg)), source_registration_sha256=reg["registration_sha256"],
                 native_sha256=case["native_sha256"], source=receipt, public_context_sha256=receipt["public_context_sha256"],
                 customer_opening_sha256=case["customer_opening_sha256"], task_start_mode=case["task_start_mode"],
                 http_timeout_seconds=control["http_timeout_seconds"], instruction_sha256=digest(instruction.encode()),
                 expected_first_worker_sha256=expected_wire, cohort=cohort, grade_native_step_cap=True)
    client_type = _PreviewClient if dry_run else OpenRouterClient
    clients = {r: client_type(m, guard, route=provider_route(connection, r), max_input_bytes=limits["max_input_bytes"],
                              timeout_seconds=control["http_timeout_seconds"]) for r, m in models.items()}
    run_id = run_id or new_id("r")
    require(all(run_id not in {b["source_run_id"], b["run_id"]} for b in banks), "Reader run identity reused")
    grader = (control["grader"], judge_model) if judge_model is not None else None
    with TemporaryDirectory() if dry_run else nullcontext(output) as path:
        with Journal(path, new_id("reader"), contract_version="1.2") as journal:
            result = run_forms_solve(journal, arm=arm, task_id=task, repetition=1, run_id=run_id,
                connection=connection, prepared=(orch, native, models, modules), guard=guard, clients=clients,
                limits=limits, instruction=instruction, matched_trial=trial, public_context_sha256=receipt["public_context_sha256"],
                written_arms={delivery["writer"]}, delivery=delivery, expected_split=case["split"], expected_domain=case["domain"],
                native_grader=grader, writer_pool=banks)
            start = journal.scan["starts"][run_id]["payload"]
            assignment = journal.state["assignments"][run_id]
            require(start["fresh_session"] and result["session_id"] != source["session_id"]
                    and start["source_run_ids"] == [b["run_id"] for b in banks] and assignment["policy"] == asdict(policy)
                    and all(snapshot_items(journal.blobs, journal.state, result[k]) == items
                            for k in ("start_snapshot_id", "snapshot_id")),
                    "Fresh reader session or assigned read-only notes changed")
            requests = [e["payload"] for e in journal.events.values() if e["type"] == "model.request_started"]
            if requests:
                first = requests[0]
                require(first["actor_role"] == "worker" and first["request_ref"]["sha256"]
                        == result["first_worker_request_sha256"] == expected_wire,
                        "Recorded first worker input differs from the verified native opening and memory delivery")
                fields = [(p["item_id"], p["version_id"], p["field"], p["source"]["kind"])
                          for e in journal.events.values() if e["type"] == "memory.input_included"
                          and (p := e["payload"])["request_id"] == first["request_id"]]
                expected = [] if select else [(items[0]["id"], items[0]["version"], f, "memory_snapshot")
                                              for f in ("title", "body")]
                require(sorted(fields) == sorted(expected), "First decision contains unexpected memory fields")
            else:
                require(result["http_calls"] == 0 and result["official_success"] is None,
                        "Reader completed or submitted a request before its registered worker decision")
            if dry_run:
                require(result["error_code"] == "FIRST_WIRE_PREVIEW" and result["http_calls"] == 0 and len(requests) == 1,
                        "No-send preview failed before the registered first decision: " + str(result["error_code"]))
                catalog = _catalog_preview(journal, result, items) if select else None
                return dict(status="prepared_only", task_id=task, arm=arm, first_worker_request_sha256=expected_wire,
                            native_sha256=case["native_sha256"], source_run_id=receipt["run_id"],
                            customer_opening_sha256=case["customer_opening_sha256"], first_memory_fields=[f[2] for f in fields],
                            page_size=page_size if select else None, candidates=len(items), catalog=catalog, http_calls=0)
            return dict(result, log_sha256=digest(journal.path.read_bytes()), billing_by_role=request_usage(journal))
