"""Offline registration of paired optional readers over immutable prior-task lessons."""

import csv
from io import StringIO
from itertools import permutations
from pathlib import Path

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import canonical, digest, read_json
from agent_memory_eval.experiments.forms_write import read_form_bank
from agent_memory_eval.recording.assets import asset_bytes, asset_text
from agent_memory_eval.recording.journal import safe_path
from agent_memory_eval.study.plan import content_text
from agent_memory_eval.study.records import first_pass_shard, sealed_rows
from agent_memory_eval.study.writer_stage import file_ref, writer_sources


PROTOCOL = Path("protocols/diagnostics/optional-transfer-03.json")


def _bank(shard, seal, task, source, released, instruction):
    _, control, rows = sealed_rows(shard, seal)
    row, = [r for r in rows if r["arm"] == "lesson"]
    result = row["result"]
    require(control["profile"]["stage"] == "write" and row["status"] == "completed"
            and row["repetition"] == 1 and row["task_id"] == task
            and row["run_id"] == released["writer_run"]
            and result["snapshot_id"] == released["snapshot"], "Unexpected lesson writer allocation")
    bank = read_form_bank(safe_path(shard, row["directory"]), expected_log_sha256=result["log_sha256"])
    item, = bank["items"]
    require(bank["snapshot_id"] == released["snapshot"] and bank["run_id"] == released["writer_run"]
            and bank["task_id"] == task and bank["arm"] == "lesson" and bank["repetition"] == 1
            and bank["source_run_id"] == source["run_id"] and bank["source_log_sha256"] == source["log_sha256"]
            and bank["public_context_sha256"] == source["public_context_sha256"]
            and bank["feedback_level"] == "result_only" and bank["result_feedback"]["success"] is source["success"]
            and bank["instruction_sha256"] == digest(instruction.encode())
            and digest(item["title"].encode()) == released["title_sha256"]
            and digest(item["body"].encode()) == released["body_sha256"],
            "Released lesson differs from its immutable source, writer, instructions or text")
    return dict(bank, journal_sha256=result["log_sha256"])


def _orders(study, benchmark, tasks, cases, banks, arms):
    candidates = {}
    for target in tasks:
        eligible = (tid for tid in banks if tid != target and cases[tid]["customer"] != cases[target]["customer"])
        candidates[target] = sorted(eligible, key=lambda tid: (digest(canonical([study, benchmark, target, tid])), tid))
        require(bool(candidates[target]), "No eligible prior lessons for a target")
    orders = list(permutations(sorted(arms)))
    blocks = sorted(tasks, key=lambda tid: (digest(canonical([study, benchmark, "arm_order", tid])), tid))
    arm_orders = {target: list(orders[i % len(orders)]) for i, target in enumerate(blocks)}
    return candidates, arm_orders


def prepare(workspace, benchmark):
    """Verify the release chain and rebuild the assigned pools without any model or environment call.

    cases/sources/banks contain different roles' inputs. The solver receives only its sealed
    opening and tool schema. Notes enter its wire through memory_list and memory_get.
    """
    workspace = Path(workspace).resolve()
    protocol_ref = file_ref(workspace, workspace / PROTOCOL)
    spec = read_json(asset_bytes(workspace, protocol_ref))
    require(spec["format"] == "agent-memory-optional-transfer/v1" and benchmark in spec["benchmarks"],
            "Expected a registered optional-transfer benchmark")
    part = spec["benchmarks"][benchmark]
    plan = read_json(asset_bytes(workspace, part["plan"]))
    original = read_json(asset_bytes(workspace, part["source_registration"]))
    folder = workspace / "runs" / plan["id"]
    registration, effective, meta = writer_sources(plan, workspace, workspace, spec["parent_source_release"])
    require(original == registration and part["source_registration"]["sha256"] == meta["source_registration_sha256"]
            and spec["arms"]["A"] == plan["reading"]["on_demand"]["tool_descriptions"],
            "Original native registration or general reader wording changed")
    reg_hash = registration["approval"]["resolved_sha256"]
    cases = {c["task_id"]: c for c in original["preflight"]["cases"] if c["scheduled_stages"] == ["source", "write"]}
    require(set(cases) == set(plan["benchmark"]["tasks"]), "Incomplete source task roster")

    report = read_json(asset_bytes(workspace, spec["parent_writer_results"]))
    bench = report["per_benchmark"][benchmark]
    require(bench["effective_sources_sha256"] == meta["effective_sources_sha256"]
            and bench["source_release_sha256"] == meta["source_release"]["sha256"], "Writer source release changed")
    checkpoint = read_json(asset_bytes(folder, dict(path="through-write.json", sha256=bench["writer_checkpoint_sha256"])))
    require(checkpoint["registration_sha256"] == part["source_registration"]["sha256"], "Mismatched writer checkpoint")
    outcomes_root = safe_path(workspace, spec["parent_writer_results"]["path"]).parent
    rows = list(csv.DictReader(StringIO(asset_text(outcomes_root, report["writer_outcomes"]))))
    lessons = [r for r in rows if r["benchmark"] == benchmark and r["form"] == "lesson"]
    index = {r["task"]: r for r in lessons}
    require(len(index) == len(lessons) and index.keys() == cases.keys(), "Incomplete or duplicate lesson release")
    writing = plan["writing"]
    instruction = (content_text(workspace, writing["instruction"]) + "\n"
                   + content_text(workspace, writing["representations"]["lesson"]))

    sources, banks, archive = {}, {}, {}
    for task in plan["benchmark"]["tasks"]:
        case, released = cases[task], index[task]
        shard, binding = first_pass_shard(workspace, folder, case, effective)
        _, _, (row,) = sealed_rows(shard, binding["seal"])
        result = row["result"]
        require(released["source_run"] == binding["run_id"]
                and (released["public_context_sha256"] or None) == binding["public_context_sha256"],
                "Writer release and final source differ")
        known = bool(case["customer"]) and not case["customer"].startswith("unresolved-")
        stored = released["status"] == "stored"
        graded = type(binding["success"]) is bool
        require(stored == graded and (not stored or released["source_success"] == str(binding["success"])),
                "Stored lesson availability or source grade changed")
        archive[task] = dict(customer_resolved=known, target_eligible=graded,
                             donor_eligible=known and stored, writer_status=released["status"],
                             source_run=binding["run_id"], source_success=binding["success"],
                             target_exclusion=None if graded else "no_graded_first_worker_start",
                             donor_exclusion=None if known and stored else (
                                 "no_stored_lesson" if not stored else "unresolved_customer"))
        if not graded:
            continue
        journal = safe_path(shard, row["directory"])
        log_hash = result["log_sha256"]
        require(result["first_worker_request_sha256"] and digest((journal / "log.jsonl").read_bytes()) == log_hash,
                "Changed sealed opening or source journal")
        source = sources[task] = dict(binding, journal=str(journal.relative_to(workspace)), log_sha256=log_hash,
                                      first_worker_request_sha256=result["first_worker_request_sha256"])
        if known:
            name = f"task-{case['task']}/write"
            banks[task] = _bank(safe_path(folder, name), checkpoint["stages"][name]["seal"],
                                task, source, released, instruction)
    tasks = list(sources)
    require(len(tasks) == part["eligible_targets"] and len(banks) == part["verified_donors"]
            and set(cases) - set(tasks) == set(part["excluded_target_tasks"]), "Pool or target eligibility changed")
    candidates, arm_orders = _orders(spec["id"], benchmark, tasks, cases, banks, spec["arms"])
    pins = dict(archive_sha256=digest(canonical(archive)), sources_sha256=digest(canonical(sources)),
                banks_sha256=digest(canonical(banks)), candidate_order_sha256=digest(canonical(candidates)),
                arm_order_sha256=digest(canonical(arm_orders)))
    require(pins == part["pins"], "Resolved archive, target opening, writer or ordering differs from registration")
    return dict(id=spec["id"], benchmark=benchmark, registration_ref=protocol_ref,
                registration_sha256=reg_hash, source_registration=part["source_registration"], plan_ref=part["plan"],
                tasks=tasks, cases={t: cases[t] for t in tasks}, sources=sources, banks=banks, archive=archive,
                candidates=candidates, arm_orders=arm_orders, arms=spec["arms"], pins=pins,
                max_page_size=spec["page_size"], advertise_list_limit=spec["advertise_list_limit"],
                max_concurrent_tasks=part["max_concurrent_tasks"], max_usd=part["max_usd"])
