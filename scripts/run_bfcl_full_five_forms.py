"""Complete the original 256 BFCL questions using the already-frozen 45-question intervention."""

import argparse
from decimal import Decimal

from bfcl_five_extension_inputs import prepare_remaining
from run_bfcl_five_forms import (
    CODE,
    ROOT,
    STUDY,
    collect,
    configuration,
    endpoints,
    file_hash,
    ordered,
    seal,
    shared_source_hash,
)

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import canonical, digest, read_json
from agent_memory_eval.experiments.batch_recovery import stage_lease
from agent_memory_eval.experiments.forms_batch import endpoint_terms
from agent_memory_eval.models.expense_ledger import read_run_reservations
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.runner.bfcl_relevance import load_inputs
from agent_memory_eval.study.bfcl_five_labels import label_one
from agent_memory_eval.study.bfcl_five_reader import read_one
from agent_memory_eval.study.bfcl_five_writers import write_one
from agent_memory_eval.study.records import read

EXTENSION = "bfcl-five-forms-256-01"
EXTENSION_CODE = ["scripts/bfcl_five_extension_inputs.py", "scripts/run_bfcl_full_five_forms.py"]


def extension_configuration():
    approval = read(ROOT / "artifacts/approvals" / (EXTENSION + ".json"))
    extension = read_json(asset_bytes(ROOT, approval["protocol"]))
    require(
        approval["id"] == extension["id"] == EXTENSION
        and extension["frame_identity"] == STUDY
        and approval["max_usd"] == extension["max_usd"]
        and approval["combined_max_usd"] == extension["combined_max_usd"]
        and approval["covered_stages"] == extension["stages"],
        "Incorrect extension authorization",
    )
    parent = read_json(asset_bytes(ROOT, extension["parent_registration"]))
    require(
        parent["code"] == {p: file_hash(ROOT / p) for p in CODE}
        and parent["shared_source_sha256"] == shared_source_hash()
        and extension["parent_protocol"]["sha256"] == parent["protocol_sha256"],
        "The first wave's intervention or dependencies changed",
    )
    for ref in [
        extension["parent_protocol"],
        extension["parent_expenses"],
        *extension["parent_stage_seals"].values(),
        *extension["parent_artifacts"].values(),
    ]:
        asset_bytes(ROOT, ref)
    previous = read_run_reservations(ROOT / extension["parent_expenses"]["path"])
    covered = sum(
        (
            Decimal(w["cost"] if w["cost"] is not None else w["reserved"])
            for seq in previous.values()
            for w in seq
        ),
        Decimal(0),
    )
    require(
        covered + Decimal(extension["max_usd"]) <= Decimal(extension["combined_max_usd"]),
        "Combined budget would exceed authorization",
    )
    return extension


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--through", choices=["prepare", "write", "relevance", "read"], default="read")
    args = parser.parse_args()
    extension = extension_configuration()
    frame = configuration()
    dispatch = {**frame, "max_usd": extension["max_usd"], "concurrency": extension["concurrency"]}
    dest = ROOT / "runs" / EXTENSION
    with stage_lease(dest):
        sources = prepare_remaining(ROOT, frame, extension)
        old = read_json(asset_bytes(ROOT, extension["parent_registration"]))["inputs"]
        require(
            len(sources) == extension["remaining_tasks"]
            and len(set(sources) | set(old)) == extension["combined_tasks"]
            and not (set(sources) & set(old)),
            "Original and extension assignments overlap or are incomplete",
        )
        reg = {
            "id": EXTENSION,
            "frame_id": STUDY,
            "code": {p: file_hash(ROOT / p) for p in [*CODE, *EXTENSION_CODE]},
            "shared_source_sha256": shared_source_hash(),
            "protocol_sha256": file_hash(ROOT / "protocols/diagnostics" / (EXTENSION + ".json")),
            "assigned": extension["remaining_assignment"],
            "inputs": {t: digest(canonical(row)) for t, row in sorted(sources.items())},
        }
        seal(dest / "registration.json", reg)
        (dest / "sources").mkdir(exist_ok=True)
        for t, row in sources.items():
            seal(dest / "sources" / (t + ".json"), row)
        print(
            f"Verified first wave of {len(old)} and {len(sources)} untouched original assignments", flush=True
        )
        if args.through == "prepare":
            return
        models = endpoints(frame)
        e = {
            k: {"id": m["id"], "revision": m["canonical_slug"], "terms": endpoint_terms({k: m})[k]}
            for k, m in models.items()
        }
        require(
            e == read(ROOT / "runs" / STUDY / "endpoints.json"),
            "Extension resolved different model endpoints",
        )
        seal(dest / "endpoints.json", e)
        jobs = [
            (t, a, lambda c, t=t, a=a: write_one(sources[t], a, frame, c))
            for t, a in ordered("write", sources, frame["forms"])
        ]
        writes = collect(dest, "write", jobs, models["worker"], dispatch)
        if args.through == "write":
            return
        memories = {t: {} for t in sources}
        for r in writes:
            if r["result"] is not None:
                memories[r["task"]][r["arm"]] = r["result"]

        def has_candidates(t):
            return all("free" in memories[s] for s in sources[t]["pool"])

        def judge(t, c):
            if not has_candidates(t):
                return {"task": t, "labels": {}, "missing_reason": "candidate_writer_unavailable"}
            return label_one(sources[t], memories, frame, c)

        packets = collect(
            dest,
            "relevance",
            [(t, "three", lambda c, t=t: judge(t, c)) for t in sorted(sources)],
            models["grader"],
            dispatch,
        )
        require(len(packets) == len(sources), "Expected one prospective label packet per target")
        if args.through == "relevance":
            return
        plan = read_json(asset_bytes(ROOT, frame["source_plan"]))
        setup = read_json(asset_bytes(ROOT, plan["benchmark"]["setup"]))
        _, is_empty = load_inputs(
            ROOT / ".local/benchmark-portability/bfcl-6ea5797",
            dict(setup, tasks={"irrelevance": sorted(sources)}),
        )

        def reader(t, a, c):
            if (a == "select" and not has_candidates(t)) or (a != "select" and a not in memories[t]):
                return {
                    "task": t,
                    "arm": a,
                    "source_success": sources[t]["source_success"],
                    "success": None,
                    "termination_reason": "candidate_writer_unavailable",
                }
            return read_one(sources[t], a, memories, frame, c, is_empty)

        jobs = [
            (t, a, lambda c, t=t, a=a: reader(t, a, c)) for t, a in ordered("read", sources, frame["arms"])
        ]
        collect(dest, "read", jobs, models["worker"], dispatch)


if __name__ == "__main__":
    main()
