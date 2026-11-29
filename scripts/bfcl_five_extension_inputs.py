"""Verify the remaining BFCL first passes under the original five-form comparison."""

from pathlib import Path

from agent_memory_eval.analysis.recorded_decisions import require, sealed_bytes
from agent_memory_eval.contracts.core import canonical, digest, read_json
from agent_memory_eval.contracts.validation import inspect_journal
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.recording.journal import safe_path
from agent_memory_eval.study.adapters import adapter_for
from agent_memory_eval.study.bfcl_five_writers import _instructions, _roster, _source, _writer_wire
from agent_memory_eval.study.writer_stage import writer_sources


def prepare_remaining(root, frame, extension):
    """Return native inputs for the 211 tasks outside the sealed 45, retaining original candidate order."""
    root = Path(root).resolve()
    require(frame["id"] == "bfcl-five-forms-45-01" and extension["remaining_tasks"] == 211,
            "Expected the full-cohort extension of the original 45-question comparison")
    if "parent_protocol" in extension:
        require(read_json(asset_bytes(root, extension["parent_protocol"])) == frame,
                "The extension has a different parent protocol")
    if "included_prior_roster" in extension:
        require(asset_bytes(root, extension["included_prior_roster"]) == asset_bytes(root, frame["roster"]),
                "The extension has a different original roster")
    plan = read_json(asset_bytes(root, frame["source_plan"]))
    require(plan["benchmark"]["adapter"] == "bfcl-relevance", "Expected the original hosted BFCL source study")
    instructions = _instructions(root, frame, plan)
    registration, sources, meta = writer_sources(plan, root, root, frame["first_pass_release"])
    native = adapter_for(plan).resolve(plan, root, root)
    record = registration["preflight"]
    require(registration == read_json(asset_bytes(root, frame["source_registration"]))
            and frame["source_registration"]["sha256"] == meta["source_registration_sha256"]
            and native["record"] == record and record["revision"] == frame["cohort"]["native_revision"],
            "The released registration differs from the pinned official BFCL questions or cohort")
    prior = {row["target_id"] for row in _roster(root, frame, native)}
    all_tasks = set(plan["benchmark"]["tasks"])
    remaining = all_tasks - prior
    require(len(prior) == 45 and len(remaining) == extension["remaining_tasks"]
            and len(plan["benchmark"]["tasks"]) == len(all_tasks) == 256
            and all_tasks == prior | remaining == sources.keys() == native["cases"].keys()
            and all(native["cases"][task][0] == "irrelevance" for task in remaining),
            "The two cohorts must cover the original 256 questions and all remaining questions must be irrelevance")

    dest = safe_path(root, Path("runs") / plan["id"])
    checkpoint = read_json(asset_bytes(dest, dict(path="through-source.json", sha256=meta["source_checkpoint_sha256"])))
    require(checkpoint["registration.json"]["sha256"] == meta["source_registration_sha256"],
            "BFCL source checkpoint belongs to another registration")
    pools = {p["target"]: p for p in record["cohort_pools"]}
    require(set(pools) == all_tasks and len(pools) == len(record["cohort_pools"]), "Duplicate or missing BFCL pools")
    result, assigned = {}, set()
    for component in record["cohort_journals"]:
        path, tasks = component["directory"], component["tasks"]
        members = set(tasks)
        require(len(members) == len(tasks) and assigned.isdisjoint(members)
                and (members <= prior or members <= remaining), "Split, repeated or unregistered BFCL component")
        assigned.update(members)
        for task in tasks:
            pool = pools[task]
            require(pool["draw"] == 1 and pool["own"] == [task] and task in pool["mixed"]
                    and len(set(pool["mixed"])) == len(pool["mixed"]) == pool["list_page_size"] == 3
                    and set(pool["mixed"]) <= members and pool["mixed"] == native["pools"][task, 1],
                    f"The original BFCL candidate identities or order differ for {task}")
        if members <= prior:
            continue
        group = path.removeprefix("cohort/")
        require(path == "cohort/" + group and group in members, "BFCL journal must use its registered anchor")
        folder = safe_path(dest, path)
        ref = checkpoint[f"{path}/log.jsonl"]
        scan = inspect_journal(sealed_bytes(folder / "log.jsonl", ref["sha256"], ref["bytes"]))
        require(not (scan["tail_bytes"] or scan["pending_requests"] or scan["incomplete_runs"])
                and set(scan["starts"]) == {sources[t]["run_id"] for t in tasks}
                and all(e["experiment_id"] == plan["id"] and e["condition_id"] == "no_memory"
                        for e in scan["starts"].values()), "Unexpected activity in a sealed BFCL source journal")
        for task in tasks:
            data = _source(folder, scan, task, sources[task], plan["id"], native)
            data.update(group=group, writer_instructions=instructions)
            wires = {form: canonical(_writer_wire(data, form)) for form in frame["forms"]}
            require(max(map(len, wires.values())) <= plan["limits"]["max_input_bytes"], "BFCL writer input exceeds its limit")
            data["writer_input_sha256"] = {form: digest(wire) for form, wire in wires.items()}
            result[task] = data
    require(assigned == all_tasks and result.keys() == remaining
            and len({s["source_session"] for s in result.values()}) == len(result),
            "The remaining BFCL source sessions do not cover distinct registered tasks")
    return result
