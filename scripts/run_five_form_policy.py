"""Write five memories per native task, freeze relevance labels and run six paired readers."""

import argparse
from collections import Counter
from decimal import Decimal
from pathlib import Path

from agent_memory_eval.analysis.recorded_decisions import RecordedDecisions, require
from agent_memory_eval.contracts.core import canonical, digest, read_json
from agent_memory_eval.contracts.validation import ROOT
from agent_memory_eval.experiments.batch_recovery import stage_lease
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.reproduction.freeze import implementation_identity
from agent_memory_eval.study.records import fixed, read
from agent_memory_eval.study.writer_stage import file_ref


STUDY = "retail-airline-five-forms-01"
PROTOCOL = Path("protocols/diagnostics") / f"{STUDY}.json"


def registration(root, workspace):
    spec_ref = file_ref(root, root / PROTOCOL)
    spec = read_json(asset_bytes(workspace, spec_ref))
    approval = read(root / "artifacts" / "approvals" / f"{STUDY}.json")
    costs = [Decimal(part[stage + "_max_usd"]) for part in spec["benchmarks"].values()
             for stage in ("writer", "relevance", "reader")]
    require(spec["id"] == approval["id"] == STUDY and spec_ref == approval["protocol"]
            and set(spec["benchmarks"]) == {"retail", "airline"}
            and len(costs) == 6 and all(c.is_finite() and c > 0 for c in costs)
            and sum(costs) <= Decimal(spec["max_usd"]) == Decimal(approval["max_usd"])
            and set(approval["covered_stages"]) == {"write", "relevance", "read"},
            "The combined stage limits must fit the registered approval")
    return spec


def configure_readers(root, workspace, reg, spec):
    order = sorted(reg["tasks"], key=lambda t: digest(canonical([STUDY, reg["benchmark"], "order", t])))
    arms = spec["arms"]
    # The six cyclic shifts balance each policy across early and late positions.
    reg["arm_orders"] = {t: arms[i % len(arms):] + arms[:i % len(arms)] for i, t in enumerate(order)}
    reg["lookup_tools"] = read_json(asset_bytes(root, spec["lookup_instruction"]))
    reg["preload_notice"] = spec["preload_notice"]
    part = spec["benchmarks"][reg["benchmark"]]
    reg["max_concurrent_tasks"] = part["reader_concurrency"]
    reg["max_usd"] = part["reader_max_usd"]
    reg["approval"] = {k: spec[k] for k in ("retry_http", "retry_cooldown_seconds", "max_attempts_per_slot")}
    # Freeze both candidate assessments before either benchmark dispatches a reader.
    reg["relevance_seals"] = {
        bench: file_ref(workspace, workspace / "runs" / STUDY / bench / "relevance" / "labels.json")
        for bench in spec["benchmarks"]
    }
    reg["relevance_seal"] = reg["relevance_seals"][reg["benchmark"]]
    return order


def check_reader(folder, reg, task, arm):
    paths = sorted((folder / task / arm).glob("attempt-*/result.json"),
                   key=lambda path: int(path.parent.name.split("-")[1]))
    require(paths, f"Missing reader result for {task}/{arm}")
    row = read(paths[-1])
    rec = RecordedDecisions(paths[-1].parent, row["run_id"], row["log_sha256"])
    require(row["task_id"] == task and row["arm"] == arm and rec.start["fresh_session"]
            and row["run_id"] != reg["sources"][task]["run_id"], "Incorrect reader assignment")
    pool = reg["candidates"][task] if arm == "select" else [task]
    form = "free" if arm == "select" else arm
    banks = [reg["banks"][src][form] for src in pool]
    require(rec.items == [b["items"][0] for b in banks]
            and rec.start["source_run_ids"] == [b["run_id"] for b in banks],
            "Reader received different memories from its registered pool")
    return row


def readers(workspace, reg, spec, phase):
    from agent_memory_eval.study.five_form_episode import run_episode
    from agent_memory_eval.study.lookup_episode import resolve_models
    from agent_memory_eval.study.lookup_execution import run_reader_tasks
    tasks = configure_readers(ROOT, workspace, reg, spec)
    first = tasks[0]
    if phase == "reader-preflight":
        return [run_episode(workspace, reg, first, arm, None, None, dry_run=True)
                for arm in reg["arm_orders"][first]]
    parent = workspace / "runs" / STUDY / reg["benchmark"]
    folder = parent / "readers"
    with stage_lease(folder):
        reg["implementation"] = implementation_identity(ROOT)
        fixed(folder / "registration.json", reg)
        registration_hash = digest(canonical(reg))
        models, judge = resolve_models(workspace, reg)
        if phase == "smoke":
            if not (folder / "smoke.json").exists():
                dry = [run_episode(workspace, reg, first, arm, None, None, dry_run=True)
                       for arm in reg["arm_orders"][first]]
                fixed(folder / "first-wire-preflight.json", dry)
            tasks = [first]
        else:
            require(read(folder / "smoke.json")["registration_sha256"] == registration_hash,
                    "Continue the same verified smoke registration")
        run_reader_tasks(workspace, folder, reg, models, judge, tasks, episode_fn=run_episode)
        counts, sessions, runs = Counter(), set(), set()
        for target in tasks:
            for arm in reg["arm_orders"][target]:
                row = check_reader(folder, reg, target, arm)
                success = row.get("official_success")
                if phase == "smoke":
                    require(type(success) is bool, "Inspect the ungraded native smoke result before expanding")
                sid = row.get("session_id")
                require(row["run_id"] not in runs and (sid is None or sid not in sessions), "Reused reader session")
                runs.add(row["run_id"])
                if sid is not None:
                    sessions.add(sid)
                counts[{True: "success", False: "failure", None: "ungraded"}[success]] += 1
        result = dict(registration_sha256=registration_hash, tasks=len(tasks), slots=len(runs), counts=dict(counts))
        fixed(folder / ("smoke.json" if phase == "smoke" else "completion.json"), result)
        return result


def main():
    from agent_memory_eval.study.five_form_writers import load_banks, prepare_sources, write_memories
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=["writer-preflight", "write", "relevance-preflight", "relevance",
                                     "reader-preflight", "smoke", "read"])
    p.add_argument("benchmark", choices=["retail", "airline"])
    p.add_argument("--workspace", type=Path, default=ROOT)
    args = p.parse_args()
    workspace = args.workspace.resolve()
    spec = registration(ROOT, workspace)
    reg = prepare_sources(workspace, ROOT, args.benchmark, spec)
    if args.phase in {"write", "writer-preflight"}:
        if args.phase == "write":
            implementation_identity(ROOT)
        result = write_memories(workspace, ROOT, reg, spec, live=args.phase == "write")
    else:
        reg["banks"] = load_banks(workspace, reg, spec)
        if args.phase.startswith("relevance"):
            from agent_memory_eval.study.five_form_relevance import grade_relevance
            if args.phase == "relevance":
                implementation_identity(ROOT)
            result = grade_relevance(workspace, ROOT, reg, spec, live=args.phase == "relevance")
            if isinstance(result.get("tasks"), dict):
                result = {k: result[k] for k in ("status", "benchmark", "inputs_sha256") if k in result} | {
                    "labeled_tasks": len(result["tasks"])}
        else:
            result = readers(workspace, reg, spec, args.phase)
    print(args.benchmark, args.phase, result, flush=True)


if __name__ == "__main__":
    main()
