"""Five fresh, isolated τ² writers for each released retail and airline first pass."""

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from time import sleep

from agent_memory_eval.analysis.recorded_decisions import RecordedDecisions, require
from agent_memory_eval.contracts.connection import provider_route
from agent_memory_eval.contracts.core import canonical, digest, read_json
from agent_memory_eval.experiments.batch_recovery import stage_lease
from agent_memory_eval.experiments.forms_batch import BatchGuard, endpoint_terms, execute_prepared
from agent_memory_eval.experiments.forms_write import read_form_bank
from agent_memory_eval.experiments.fresh_forms import CostReservations
from agent_memory_eval.experiments.paired_repetitions import FORMS
from agent_memory_eval.memory.writing import REQUIRED_STORE_CONTRACT, writer_template
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.recording.journal import safe_path
from agent_memory_eval.reproduction.freeze import implementation_identity
from agent_memory_eval.study.adapters import adapter_for
from agent_memory_eval.study.adapters.tau_banking import shard_profile, study_design, study_jobs
from agent_memory_eval.study.adapters.tau_writer_stage import _writer_models
from agent_memory_eval.study.cohort import pool_sources
from agent_memory_eval.study.followup_budget import approval_amount
from agent_memory_eval.study.orchestrator import run_stages
from agent_memory_eval.study.plan import content_text
from agent_memory_eval.study.records import read, sealed_rows, source_from
from agent_memory_eval.study.transfer import OUTCOME_LINES
from agent_memory_eval.study.writer_stage import file_ref, writer_sources


def _settings(workspace, root, benchmark, spec):
    part = spec["benchmarks"][benchmark]
    require(spec["id"] == "retail-airline-five-forms-01" and benchmark in {"retail", "airline"}
            and tuple(spec["forms"]) == FORMS, "Unknown native five-form writer schedule")
    plan = read_json(asset_bytes(root, part["plan"]))
    require(read_json(asset_bytes(workspace, part["plan"])) == plan and plan["benchmark"]["adapter"] == "tau2-" + benchmark
            and plan["models"]["profile"] == spec["model_profile"], "Original native study or worker model changed")
    template = read_json(asset_bytes(root, spec["form_plan"]))
    domain_ref = file_ref(root, root / f"protocols/studies/fresh/fresh-{benchmark}-r2.json")
    fresh = read_json(asset_bytes(root, domain_ref))
    old = plan["writing"]
    require(fresh["writing"] == template["writing"] and fresh["benchmark"]["adapter"] == plan["benchmark"]["adapter"]
            and fresh["writing"]["instruction"] == old["instruction"]
            and fresh["writing"]["feedback"] == old["feedback"] == "result_only"
            and tuple(fresh["writing"]["representations"]) == FORMS,
            "The five original form prompts, shared instruction or binary feedback changed")
    lines = {k: content_text(root, v) for k, v in fresh["writing"]["representations"].items()}
    suffixes = set()
    for form, item in old["representations"].items():
        text = content_text(root, item)
        require(text.startswith(lines[form] + " "), "Old writer no longer starts with its original form instruction")
        suffixes.add(text[len(lines[form]):])
    require(set(old["representations"]) == {"fact", "lesson"} and len(suffixes) == 1,
            "Expected the same task-outcome instruction on both original writing forms")
    suffix, = suffixes
    require(all(line in suffix for line in OUTCOME_LINES.values()), "Original full-task outcome lines changed")
    # Both instructions in these pinned source plans are file refs. Configuration only reads them.
    require("path" in old["instruction"] and all("path" in r["notice"] for r in plan["reading"].values() if "notice" in r),
            "Source study must have immutable instruction files")
    _, cfg, conn, _, _ = adapter_for(plan)._configure(plan, workspace, root)
    cfg["name"] = spec["id"] + "-" + benchmark
    cfg["writing"]["lines"] = {form: line + suffix for form, line in lines.items()}
    require(cfg["writing"]["completion_contract"] == REQUIRED_STORE_CONTRACT
            and cfg["writing"]["proposed_limits"]["bank_items"] == 1, "Each writer must store exactly one new item")
    return plan, cfg, conn, domain_ref


def _first_inputs(conn, cfg, source, instruction):
    worker = conn["worker"]
    model = dict(worker["parameters"], model=worker["model_id"], stream=False, seed=cfg["writer_seed"],
                 provider=provider_route(conn, "worker"))
    messages = [dict(role="user", content=source.public_context),
                dict(role="user", content=canonical(source.feedback_message("result_only")).decode())]
    checks = {}
    for form, line in cfg["writing"]["lines"].items():
        wire = writer_template(model, instruction + "\n" + line, completion_contract=REQUIRED_STORE_CONTRACT)
        wire["messages"] = [wire.pop("system"), *messages]
        data = canonical(wire)
        require(len(data) <= cfg["writing"]["proposed_limits"]["input_bytes"], "First writer request exceeds its limit")
        checks[form] = dict(sha256=digest(data), bytes=len(data))
    return checks


def prepare_sources(workspace, root, benchmark, spec):
    """Read the released final attempts and the original, target-specific shuffled candidate IDs."""
    workspace, root = Path(workspace).resolve(), Path(root).resolve()
    part = spec["benchmarks"][benchmark]
    plan, cfg, conn, domain_forms = _settings(workspace, root, benchmark, spec)
    registered, effective, meta = writer_sources(plan, workspace, root, spec["first_pass_release"])
    require(registered == read_json(asset_bytes(workspace, part["source_registration"]))
            and part["source_registration"]["sha256"] == meta["source_registration_sha256"]
            and registered["endpoint_terms"] == cfg["expected_endpoint_terms"], "Original source registration changed")
    original = registered["approval"]["resolved_sha256"]
    record = registered["preflight"]
    tasks = plan["benchmark"]["tasks"]
    require(len(tasks) == len(set(tasks)) == part["count"] and record["domain"] == benchmark,
            "Unexpected number of official first passes")
    cases = {c["task_id"]: c for c in record["cases"] if c["scheduled_stages"] == ["source", "write"]}
    candidates = {c["task_id"]: c["pool_sources"] for c in record["cases"] if c["scheduled_stages"] == ["solve"]}
    require(len(record["cases"]) == 2 * len(tasks) and set(cases) == set(candidates) == set(tasks)
            and len(effective) == len(tasks), "Incomplete or duplicate source and candidate registrations")
    instruction = content_text(root, cfg["writing"]["common_instruction_ref"])
    sources, wires = {}, {}
    for task in tasks:
        case = cases[task]
        pool = candidates[task]
        require(pool == pool_sources(plan, task) and len(set(pool)) == len(pool) == spec["candidate_count"] == 3
                and task in pool and set(pool) <= cases.keys(), "Mixed candidate identities or order changed")
        binding = effective[case["task"]]
        folder = safe_path(workspace, binding["folder"])
        _, ctl, (row,) = sealed_rows(folder, binding["seal"])
        result = row["result"]
        require((ctl["profile"]["registration_sha256"], ctl["profile"]["case"], ctl["design"]["stage"]) ==
                (original, case["task"], "source") and row["run_id"] == binding["run_id"]
                and type(binding["success"]) is bool and result["official_success"] is binding["success"],
                "The released first pass is ungraded or belongs to another task")
        source = source_from(folder, task, binding=binding)
        require(source and (source.source_run_id, source.official_success, source.public_context_sha256) ==
                (binding["run_id"], binding["success"], binding["public_context_sha256"]),
                "First-pass public projection or outcome differs from the release")
        journal = safe_path(folder, row["directory"])
        log = RecordedDecisions(journal, row["run_id"], source.source_log_sha256)
        first = next(r for r in log.requests if r["actor_role"] == "worker")
        first_hash = first["request_ref"]["sha256"]
        session = log.scan["starts"][row["run_id"]]["session_id"]
        require(first_hash == result["first_worker_request_sha256"] and digest(canonical(log.blobs.get(first["request_ref"]))) == first_hash
                and session == result["session_id"], "First source session or recorded opening changed")
        sources[task] = dict(binding, journal=str(journal.relative_to(workspace)), log_sha256=source.source_log_sha256,
                             first_worker_request_sha256=first_hash, session_id=session,
                             outcome_event_id=source.outcome_event_id)
        wires[task] = _first_inputs(conn, cfg, source, instruction)
    for key in ("run_id", "session_id", "log_sha256", "journal"):
        require(len({s[key] for s in sources.values()}) == len(tasks), "First passes must use distinct sources and sessions")
    return dict(id=spec["id"], benchmark=benchmark, registration_sha256=original,
                source_registration=part["source_registration"], plan_ref=part["plan"], form_plan=domain_forms,
                first_pass_release=spec["first_pass_release"], tasks=list(tasks), cases=cases, sources=sources,
                candidates=candidates, first_writer_inputs=wires)


def _directory(workspace, reg):
    return safe_path(workspace, Path("runs") / reg["id"] / reg["benchmark"] / "writers")


def _scope(reg, spec):
    part = spec["benchmarks"][reg["benchmark"]]
    require(reg["id"] == spec["id"] and reg["plan_ref"] == part["plan"]
            and reg["source_registration"] == part["source_registration"] and reg["first_pass_release"] == spec["first_pass_release"]
            and len(reg["tasks"]) == part["count"] and set(reg["tasks"]) == reg["cases"].keys() == reg["sources"].keys()
            == reg["first_writer_inputs"].keys(), "Writer registration differs from the source schedule")
    return dict(format="agent-memory-retail-airline-writers/v1", id=reg["id"], benchmark=reg["benchmark"],
                study_sha256=digest(canonical(spec)), resolved_sources_sha256=digest(canonical(reg)),
                registration_sha256=reg["registration_sha256"], source_registration=reg["source_registration"],
                first_pass_release=reg["first_pass_release"], form_plan=reg["form_plan"],
                assignments=len(reg["tasks"]) * len(FORMS), forms=list(FORMS),
                writer_max_usd=str(approval_amount(part["writer_max_usd"])), writer_concurrency=part["writer_concurrency"])


def _write_shard(args):
    common, case, stage, grant = args
    workspace, folder = Path(common["workspace"]), Path(common["output"])
    cfg, conn, task = common["cfg"], common["conn"], case["task_id"]
    source_row = common["sources"][task]
    source = source_from(safe_path(workspace, source_row["folder"]), task, binding=source_row)
    require(source and (source.source_run_id, source.source_log_sha256, source.result_receipt()) ==
            (source_row["run_id"], source_row["log_sha256"],
             dict(success=source_row["success"], outcome_event_id=source_row["outcome_event_id"])),
            "Writer source changed since registration")
    jobs = study_jobs(case, "write")
    design = study_design(cfg, case, "write", source)
    cohort, = design["source"]["cohort"]
    cohort["first_writer_inputs"] = {form: v["sha256"] for form, v in common["wires"][task].items()}
    design["attempt_stage"] = stage
    profile = shard_profile(cfg, case, "write", grant, jobs)
    profile["attempt_stage"] = stage
    task_dir = safe_path(folder, "task-" + case["task"])
    dest = safe_path(task_dir, stage)
    models = common["models"]
    with stage_lease(task_dir):
        if not (dest / "completion.json").exists():
            guard = BatchGuard(**profile["guards"])
            reserve = CostReservations(dest, dict(codes=common["retry_http"], maximum_per_stage=len(jobs),
                                        reserve_uncertain_transport=True), guard, models)
            plan = dict(sources={task: source}, connection=conn, jobs=jobs,
                        summary=dict(native_sha256=case["native_sha256"], jobs_sha256=design["allocation"]["jobs_sha256"]))
            execute_prepared(profile, workspace, dest, common["identity"], design, plan, models, guard, close_cost=reserve)
        _, control, rows = sealed_rows(dest)
        require(control["implementation"] == common["identity"] and control["design"] == design
                and control["profile"] == profile and endpoint_terms(control["model_catalog_entries"]) == endpoint_terms(models)
                and len(rows) == len(jobs) and all(all(r[k] == v for k, v in j.items()) for r, j in zip(rows, jobs)),
                "Existing writer shard differs from its grant, source, instructions or arm order")


def _groups(folder, reg, spec):
    cases = [dict(reg["cases"][task], representations=list(FORMS)) for task in reg["tasks"]]
    codes = {f"HTTP_{n}" for n in spec["retry_http"]}
    for attempt in range(1, spec["max_attempts_per_slot"] + 1):
        stage = "write" if attempt == 1 else f"write-retry-{attempt}"
        yield stage, stage, cases
        if attempt == spec["max_attempts_per_slot"]:
            return
        again, latest = [], 0
        for case in cases:
            path = folder / ("task-" + case["task"]) / stage
            if not (path / "completion.json").is_file():
                continue
            close, _, rows = sealed_rows(path)
            forms = [r["arm"] for r in rows if (r.get("result") or {}).get("error_code") in codes]
            if forms:
                again.append(dict(case, representations=forms))
                latest = max(latest, datetime.fromisoformat(close["ended_at"]).timestamp())
        if not again:
            return
        cooldown = spec["retry_cooldown_seconds"][attempt - 1]
        sleep(max(0, latest + cooldown - datetime.now(timezone.utc).timestamp()))
        cases = again


def write_memories(workspace, root, reg, spec, *, live):
    """Prepare every first writer input or run the registered writer-only, per-domain grant."""
    workspace, root = Path(workspace).resolve(), Path(root).resolve()
    scope = _scope(reg, spec)
    _, cfg, conn, form_ref = _settings(workspace, root, reg["benchmark"], spec)
    require(form_ref == reg["form_plan"], "Different original form plan")
    sizes = [row["bytes"] for task in reg["tasks"] for row in reg["first_writer_inputs"][task].values()]
    require(len(sizes) == scope["assignments"] and max(sizes) <= cfg["writing"]["proposed_limits"]["input_bytes"]
            and all(set(reg["first_writer_inputs"][task]) == set(FORMS) for task in reg["tasks"]),
            "Invalid prepared writer input schedule")
    preview = dict(benchmark=reg["benchmark"], assignments=scope["assignments"], sources=len(reg["tasks"]),
                   first_request_bytes=[min(sizes), max(sizes)], first_requests_sha256=digest(canonical(reg["first_writer_inputs"])),
                   writer_max_usd=scope["writer_max_usd"])
    if not live:
        _writer_models(root, cfg, conn["worker"], live=False)
        return dict(preview, status="prepared_only", http_calls=0)
    folder = _directory(workspace, reg)
    if (folder / "completion.json").exists():
        return _evidence(folder, scope, preview)
    identity = implementation_identity(root)
    cfg["registration_sha256"] = digest(canonical(scope))
    models = _writer_models(root, cfg, conn["worker"], live=True)
    registration = dict(scope, implementation=identity, endpoint_terms=endpoint_terms(models))
    common = dict(workspace=str(workspace), output=str(folder), cfg=cfg, conn=conn, identity=identity,
                  sources=reg["sources"], wires=reg["first_writer_inputs"], models=models, retry_http=spec["retry_http"])
    run_stages(folder, registration, _groups(folder, reg, spec), (_write_shard, common),
               total_usd_limit=scope["writer_max_usd"], max_concurrent=scope["writer_concurrency"], shard_root=folder,
               verify_sealed=lambda case, stage, grant: _write_shard((common, case, stage, grant)))
    return _evidence(folder, scope, preview)


def _closed(folder, scope):
    registration = read(folder / "registration.json")
    require(all(registration[k] == v for k, v in scope.items()), "Writer stage has another immutable registration")
    close = read(folder / "completion.json")
    require(close["registration_sha256"] == digest((folder / "registration.json").read_bytes())
            and Decimal(close["total_covered_usd"]) <= Decimal(scope["writer_max_usd"]),
            "Writer completion does not belong to the funding grant")
    return close, registration


def _evidence(folder, scope, preview):
    close, _ = _closed(folder, scope)
    entries = close["stages"].values()
    reported = sum((Decimal(e["reported"]) for e in entries), Decimal(0))
    held = sum((Decimal(e["held"]) for e in entries), Decimal(0))
    require(reported + held == Decimal(close["total_covered_usd"]), "Writer grant accounting differs")
    stored = sum(sum(r["status"] == "completed" for r in sealed_rows(safe_path(folder, name), e["seal"])[2])
                 for name, e in close["stages"].items() if e.get("seal"))
    return dict(preview, status="completed" if stored == scope["assignments"] else "incomplete",
                stored=stored, reported_usd=str(reported), held_usd=str(held), total_covered_usd=close["total_covered_usd"],
                http_calls=sum(e["http"] for e in entries), completion_sha256=digest((folder / "completion.json").read_bytes()))


def load_banks(workspace, reg, spec):
    """Reopen every new writer's actual stored item, version, source feedback, wire and session."""
    workspace = Path(workspace).resolve()
    scope = _scope(reg, spec)
    folder = _directory(workspace, reg)
    close, registration = _closed(folder, scope)
    _, cfg, _, form_ref = _settings(workspace, workspace, reg["benchmark"], spec)
    require(form_ref == reg["form_plan"], "Writer prompts belong to another registration")
    instruction = content_text(workspace, cfg["writing"]["common_instruction_ref"])
    banks = {task: {} for task in reg["tasks"]}
    runs = {s["run_id"] for s in reg["sources"].values()}
    sessions = {s["session_id"] for s in reg["sources"].values()}
    snapshots, versions = set(), set()
    names = {case["task"]: task for task, case in reg["cases"].items()}
    stages = {"write", *(f"write-retry-{i}" for i in range(2, spec["max_attempts_per_slot"] + 1))}
    for name, entry in close["stages"].items():
        case_name, stage = name.split("/")
        task = names[case_name.removeprefix("task-")]
        shard = safe_path(folder, name)
        require(entry.get("seal") and stage in stages, f"Missing registered writer stage for {task}")
        _, ctl, rows = sealed_rows(shard, entry["seal"])
        source = reg["sources"][task]
        require(ctl["implementation"] == registration["implementation"] and ctl["profile"]["name"] == cfg["name"]
                and ctl["profile"]["registration_sha256"] == digest(canonical(scope))
                and ctl["profile"]["case"] == reg["cases"][task]["task"]
                and ctl["design"]["attempt_stage"] == ctl["profile"]["attempt_stage"] == stage
                and ctl["design"]["writing"] == cfg["writing"] and ctl["design"]["stage"] == "write"
                and endpoint_terms(ctl["model_catalog_entries"]) == registration["endpoint_terms"]
                and ctl["source_outcomes"] == {task: source["success"]}, "Wrong writer grant, runtime, or source")
        for row in rows:
            require(row["phase"] == "write" and row["task_id"] == task and row["repetition"] == 1
                    and row["arm"] in FORMS and row["run_id"] not in runs, "Duplicate or unregistered writer allocation")
            runs.add(row["run_id"])
            result = row.get("result") or {}
            if result.get("session_id"):
                require(result["session_id"] not in sessions, "A writer reused another writer or source session")
                sessions.add(result["session_id"])
            if row["status"] != "completed":
                continue
            form = row["arm"]
            journal = safe_path(shard, row["directory"])
            bank = read_form_bank(journal, expected_log_sha256=result["log_sha256"])
            item, = bank["items"]
            log = RecordedDecisions(journal, row["run_id"], result["log_sha256"])
            first = log.requests[0]
            expected = reg["first_writer_inputs"][task][form]["sha256"]
            require(form not in banks[task] and result["record_kind"] == "observed" and result["status"] == "completed"
                    and log.scan["starts"][row["run_id"]]["session_id"] == result["session_id"]
                    and {r["actor_role"] for r in log.requests} == {"writer"} and first["request_ref"]["sha256"] == expected
                    and bank["run_id"] == row["run_id"] == result["run_id"] and bank["snapshot_id"] == result["snapshot_id"]
                    and bank["task_id"] == task and bank["repetition"] == 1 and bank["arm"] == form
                    and bank["completion_contract"] == REQUIRED_STORE_CONTRACT and bank["feedback_level"] == "result_only"
                    and bank["result_feedback"] == dict(success=source["success"], outcome_event_id=source["outcome_event_id"])
                    and (bank["source_run_id"], bank["source_log_sha256"], bank["public_context_sha256"]) ==
                    (source["run_id"], source["log_sha256"], source["public_context_sha256"])
                    and bank["instruction_sha256"] == digest((instruction + "\n" + cfg["writing"]["lines"][form]).encode())
                    and item["title"].strip() and item["id"] and item["version"] and item["body"].splitlines()[:1]
                    == [OUTCOME_LINES["success" if source["success"] else "failure"]]
                    and bank["snapshot_id"] not in snapshots and item["version"] not in versions,
                    f"Writer text, outcome, first request or provenance differs for {task}/{form}")
            versions.add(item["version"])
            snapshots.add(bank["snapshot_id"])
            banks[task][form] = dict(bank, journal_sha256=result["log_sha256"])
    missing = [(task, form) for task in reg["tasks"] for form in FORMS if form not in banks[task]]
    require(not missing, f"Missing {len(missing)} registered writer items: {missing[:10]}")
    return banks
