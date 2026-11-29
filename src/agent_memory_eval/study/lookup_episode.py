"""One fresh native consultation with an optional, read-only catalog of other tasks' lessons."""

from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import canonical, digest, new_id, read_json
from agent_memory_eval.experiments.forms_batch import endpoint_terms, request_usage
from agent_memory_eval.experiments.forms_solve import run_forms_solve
from agent_memory_eval.experiments.matched_trial import target_opening_receipt
from agent_memory_eval.memory.preparation import snapshot_items
from agent_memory_eval.memory.tools import memory_tools
from agent_memory_eval.models.openrouter import OpenRouterClient, ProviderError
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.recording.journal import Journal, safe_path
from agent_memory_eval.runner.tau2_baseline import build_baseline_orchestrator, native_config
from agent_memory_eval.study.adapters.tau_banking import modules_for, study_models
from agent_memory_eval.study.plan import model_profile
from agent_memory_eval.study.records import sealed_rows


def _model_controls(workspace, registration):
    parent = read_json(asset_bytes(workspace, registration["source_registration"]))
    plan = read_json(asset_bytes(workspace, registration["plan_ref"]))
    require(parent["preflight"]["plan_sha256"] == digest(canonical(plan))
            and parent["preflight"].get("native_step_cap") == "retain_official_zero_and_public_experience"
            and digest(canonical(parent["preflight"])) == registration["registration_sha256"],
            "Different source study or plan")
    profile = model_profile(plan, workspace)
    terms = parent["endpoint_terms"]
    require(terms == {r: profile["endpoint_terms"][r] for r in terms},
            "Source and registered model terms disagree")
    return profile, terms


def _check_models(profile, terms, models):
    require(set(models) <= terms.keys()
            and endpoint_terms(models) == {r: terms[r] for r in models}
            and all(m["canonical_slug"] == profile["expected_revisions"][r] for r, m in models.items()),
            "Model revision, provider or price differs from the source study")


def resolve_models(workspace, registration):
    """Resolve the live catalog once per study launch, before dispatching child processes."""
    workspace = Path(workspace)
    profile, terms = _model_controls(workspace, registration)
    connection = read_json(asset_bytes(workspace, profile["connection"]))
    models, judge = study_models(dict(expected_endpoint_terms=terms, judge=profile["judge"]), connection)
    current = dict(models, grader=judge) if judge is not None else models
    require(current.keys() == terms.keys(), "The launch must resolve every registered role")
    _check_models(profile, terms, current)
    return models, judge


def _opening(workspace, registration, task):
    case, source = registration["cases"][task], registration["sources"][task]
    folder = safe_path(workspace, source["folder"])
    _, control, (row,) = sealed_rows(folder, source["seal"])
    original = registration["registration_sha256"]
    require(case["task_id"] == task and type(source["success"]) is bool
            and (control["profile"]["case"], control["profile"]["registration_sha256"], control["design"]["stage"])
            == (case["task"], original, "source")
            and (row["task_id"], row["arm"], row["run_id"], row["result"]["official_success"])
            == (task, "no_memory", source["run_id"], source["success"])
            and row["result"]["log_sha256"] == source["log_sha256"], "Different target first pass")
    directory = safe_path(folder, row["directory"])
    require(directory == safe_path(workspace, source["journal"]), "Different target journal")
    receipt, details = target_opening_receipt(directory, row, dict(case, registration_sha256=original), include_native=True)
    require(digest(canonical(details["first_wire"])) == row["result"]["first_worker_request_sha256"]
            and details["session_id"] == row["result"]["session_id"], "Different first decision or source session")
    return case, receipt, details


def _pool(registration, task, arm):
    sources = registration["candidates"][task]
    banks = [registration["banks"][t] for t in sources]
    require(banks and task not in sources and len(set(sources)) == len(banks)
            and all(bank["task_id"] == t and bank["arm"] == "lesson" and len(bank["items"]) == 1
                    and registration["cases"][t]["customer"] != registration["cases"][task]["customer"]
                    for t, bank in zip(sources, banks)), "Expected independent registered lesson banks")
    descriptions = registration["arms"][arm]
    require(set(descriptions) == {"memory_list", "memory_get"} and registration["max_page_size"] == 4
            and registration["advertise_list_limit"] is True,
            "Each reader requires two registered descriptions and a fixed list maximum of four")
    return banks, dict(writer="lesson", read_mode="on_demand", pool="other_tasks", source_tasks=sources,
                       sources_sha256=digest(canonical(banks)), tool_descriptions=descriptions)


class _PreviewClient(OpenRouterClient):
    def respond(self, request):
        raise ProviderError("FIRST_WIRE_PREVIEW")


class _NoSend:
    """Prevent submission even if a preview unexpectedly reaches the native grader."""
    calls = 0
    unknown_cost = False
    deadline = float("inf")

    def before(self, request, model):
        raise ProviderError("PREVIEW_FORBIDS_SUBMISSION")


def run_episode(workspace, registration, task_spec, arm, output, guard, *, models=None, judge_model=None,
                dry_run=False, run_id=None):
    """Run one assignment; the caller holds the cost grant and uses a separate process per active episode.

    A dry run exercises the same reset, memory binding and first dispatch in a temporary journal.
    It stops at the first worker wire without any network access and returns only preparation evidence.
    """
    workspace, task = Path(workspace).resolve(), task_spec
    require(task in registration["tasks"] and arm in {"A", "B", "C"}, "Unregistered target or arm")
    banks, delivery = _pool(registration, task, arm)
    case, receipt, source = _opening(workspace, registration, task)
    control = source["control"]
    connection, limits = control["config"], control["limits"]
    require(case["domain"] == {"bank": "banking_knowledge", "airline": "airline"}[registration["benchmark"]]
            and bool(case.get("banking_nl_assertion_judge")) == (control["grader"] is not None),
            "Unexpected target domain or native judge")
    if dry_run:
        models, judge_model, guard = source["models"], source.get("judge_model"), _NoSend()
    require(guard is not None and models is not None and set(models) == {"worker", "user_simulator"},
            "A live episode requires its batch guard and launch-resolved models")
    grader = None
    current = dict(models)
    if control["grader"] is not None:
        require(judge_model is not None, "Active native assertions require their registered grader")
        current["grader"] = judge_model
        grader = control["grader"], judge_model
    _check_models(*_model_controls(workspace, registration), current)
    modules = modules_for(str(workspace))
    from tau2.multilingual.runtime import load_run_language
    from tau2.runner.helpers import select_run_tasks
    native = native_config(connection)
    target, = select_run_tasks(native, load_run_language(native))
    orch, native = build_baseline_orchestrator(connection, target.model_dump(mode="json"))

    trial = dict(registration_sha256=digest(canonical(registration)),
                 source_registration_sha256=registration["registration_sha256"], native_sha256=case["native_sha256"],
                 source=receipt, public_context_sha256=receipt["public_context_sha256"],
                 customer_opening_sha256=case["customer_opening_sha256"], task_start_mode=case["task_start_mode"],
                 http_timeout_seconds=control["http_timeout_seconds"], instruction_sha256=digest(b""),
                 banking_nl_assertion_judge=bool(grader), grade_native_step_cap=True,
                 other_task_lookup=dict(page_size=registration["max_page_size"], source_tasks=delivery["source_tasks"],
                                        sources_sha256=delivery["sources_sha256"]))
    wire = deepcopy(source["first_wire"])
    wire["tools"].extend(memory_tools(["memory_list", "memory_get"], page_size=registration["max_page_size"],
                                      read_descriptions=delivery["tool_descriptions"]))
    expected_wire = digest(canonical(wire))
    client_type = _PreviewClient if dry_run else OpenRouterClient
    clients = {r: client_type(m, guard, route=connection[r]["provider"], max_input_bytes=limits["max_input_bytes"],
                              timeout_seconds=control["http_timeout_seconds"]) for r, m in models.items()}
    run_id = run_id or new_id("r")
    require(run_id != receipt["run_id"] and all(run_id != b["run_id"] for b in banks), "Reused reader run")
    with TemporaryDirectory() if dry_run else nullcontext(output) as path:
        with Journal(path, new_id("lookup"), contract_version="1.2") as journal:
            result = run_forms_solve(journal, arm=arm, task_id=task, repetition=1, run_id=run_id,
                connection=connection, prepared=(orch, native, models, modules), guard=guard, clients=clients,
                limits=limits, instruction="", matched_trial=trial, public_context_sha256=receipt["public_context_sha256"],
                written_arms={"lesson"}, delivery=delivery, expected_split=case["split"], expected_domain=case["domain"],
                native_grader=grader, writer_pool=banks)
            require(result["session_id"] != source["session_id"] and journal.scan["starts"][run_id]["payload"]["fresh_session"]
                    and snapshot_items(journal.blobs, journal.state, result["snapshot_id"]) == [b["items"][0] for b in banks],
                    "Reader reused a session or changed its read-only pool")
            if result["first_worker_request_sha256"] is not None:
                require(result["first_worker_request_sha256"] == expected_wire,
                        "First worker request differs from the original outside its two registered tools")
            if dry_run:
                require(result["error_code"] == "FIRST_WIRE_PREVIEW" and result["http_calls"] == 0
                        and result["requests_by_role"]["worker"] == 1 and result["first_worker_request_sha256"] == expected_wire,
                        "Native wire preview did not reach the registered first decision: " + str(result["error_code"]))
                return dict(status="prepared_only", task_id=task, arm=arm, first_worker_request_sha256=expected_wire,
                            native_sha256=case["native_sha256"], source_run_id=receipt["run_id"], page_size=4,
                            candidates=len(banks), http_calls=0)
            return dict(result, log_sha256=digest(journal.path.read_bytes()), billing_by_role=request_usage(journal))
