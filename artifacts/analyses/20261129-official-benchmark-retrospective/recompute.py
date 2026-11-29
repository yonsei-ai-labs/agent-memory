"""Rebuild the retrospective policy comparison and the two original slide-audit tables."""

import argparse
import csv
import json
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from statistics import median

from agent_memory_eval.analysis.cohort_bootstrap import CohortBootstrap, interval

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
STUDY = ROOT / "artifacts/studies/own-mixed-readers-final-01"
BENCHMARKS = ("bank", "retail", "airline", "bfcl")
FORMS = ("fact", "lesson")
BASE_CELLS = ("fact__preload__own", "lesson__preload__own", "lesson__on_demand__own")
FIRST_OUTCOME = {"both_success": "True", "loss": "True", "gain": "False", "both_failure": "False"}
METRICS = (
    "business_calls", "tokens", "worker_input_tokens", "worker_output_tokens",
    "user_simulator_input_tokens", "user_simulator_output_tokens", "requests", "customer_turns",
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def reader_allocations():
    path = STUDY / "reader-allocations.csv"
    if sha256(path.read_bytes()).hexdigest() != read_json(STUDY / "summary.json")["reader_allocations_sha256"]:
        raise ValueError("Reader allocations differ from the published data")
    with path.open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


def selected_tasks(rows):
    for domain in BENCHMARKS:
        plan_path = ROOT / f"protocols/studies/cohort/own-mixed-{domain}-01.json"
        earlier_plan = ROOT / f"protocols/studies/fresh/fresh-{domain}-r1.json"
        registered = set(read_json(plan_path)["benchmark"]["tasks"])
        excluded = set(read_json(earlier_plan)["benchmark"]["tasks"])
        if domain == "retail":
            excluded.add("103")
        domain_rows = [r for r in rows if r["benchmark"] == domain]
        if {r["task"] for r in domain_rows} != registered:
            raise ValueError(f"{domain} does not match the registered tasks")
        bootstrap = CohortBootstrap(r["memory_group"] for r in domain_rows)
        by_task = defaultdict(dict)
        for row in domain_rows:
            if row["task"] in excluded or row["success"] == "" or row["first_pass_success"] == "":
                continue
            if not row["reader_opening_sha256"] or row["reader_opening_sha256"] != row["first_pass_opening_sha256"]:
                raise ValueError(f"Opening mismatch in {row['reader_run']}")
            cells = by_task[row["task"]]
            if row["condition"] in cells:
                raise ValueError(f"Duplicate condition for {domain}/{row['task']}")
            cells[row["condition"]] = row
        eligible = [cells for cells in by_task.values() if all(key in cells for key in BASE_CELLS)]
        if domain == "bfcl":
            for name, expected in (("call_required", "True"), ("call_unnecessary", "False")):
                cases = [c for c in eligible if c[BASE_CELLS[0]]["bfcl_expected_call"] == expected]
                yield domain, name, cases, excluded, bootstrap
        else:
            yield domain, "dialogue", eligible, excluded, bootstrap


def effort(pairs, before_prefix):
    result = {}
    for metric in METRICS:
        old_key, new_key = f"{before_prefix}_{metric}", f"reader_{metric}"
        values = [(int(a[old_key]), int(b[new_key])) for a, b in pairs if a[old_key] != "" and b[new_key] != ""]
        if values and len(values) != len(pairs):
            raise ValueError(f"Partially measured {metric} in a published group")
        result[f"{metric}_before_sum"] = sum(a for a, _ in values) if values else None
        result[f"{metric}_after_sum"] = sum(b for _, b in values) if values else None
        if metric == "tokens":
            deltas = [b - a for a, b in values]
            result["tokens_paired_median_delta"] = median(deltas) if values else None
            result["tokens_more"] = sum(d > 0 for d in deltas)
            result["tokens_less"] = sum(d < 0 for d in deltas)
            result["tokens_equal"] = sum(d == 0 for d in deltas)
    return result


def composition_rows(domain, group, tasks, excluded, bootstrap):
    for form in FORMS:
        own, mixed = f"{form}__preload__own", f"{form}__preload__mixed"
        available = [(c[own], c[mixed]) for c in tasks if mixed in c]
        clean_sources = [(a, b) for a, b in available if excluded.isdisjoint(json.loads(b["assigned_sources"]))]
        for scope, pairs in (("target", available), ("target_and_sources", clean_sources)):
            wins = sum(a["success"] == "False" and b["success"] == "True" for a, b in pairs)
            losses = sum(a["success"] == "True" and b["success"] == "False" for a, b in pairs)
            by_group = defaultdict(list)
            for a, b in pairs:
                by_group[a["memory_group"]].append(int(b["success"] == "True") - int(a["success"] == "True"))
            limits = interval(bootstrap.estimates(by_group), len(by_group))["percentile_interval"]
            yield {
                "benchmark": domain, "task_type": group, "form": form, "filter": scope, "pairs": len(pairs),
                "own_success": sum(a["success"] == "True" for a, _ in pairs),
                "mixed_success": sum(b["success"] == "True" for _, b in pairs),
                "mixed_only_success": wins, "own_only_success": losses,
                "success_delta_pp": round(100 * (wins - losses) / len(pairs), 4) if pairs else None,
                "success_ci_low_pp": round(100 * limits[0], 4) if limits else None,
                "success_ci_high_pp": round(100 * limits[1], 4) if limits else None,
                **effort(pairs, "reader"),
            }


def transition_rows(domain, group, tasks):
    for form in FORMS:
        for bank in ("own", "mixed"):
            key = f"{form}__preload__{bank}"
            observed = [c[key] for c in tasks if key in c]
            for transition, first in FIRST_OUTCOME.items():
                rows = [r for r in observed if r["transition"] == transition]
                denominator = sum(r["first_pass_success"] == first for r in observed)
                yield {
                    "benchmark": domain, "task_type": group, "form": form, "bank": bank,
                    "transition": transition, "pairs": len(rows), "first_outcome_n": denominator,
                    "transition_pct": round(100 * len(rows) / denominator, 4) if denominator else None,
                    **effort([(r, r) for r in rows], "first_pass"),
                }


def direct_policy_rows(allocations):
    """Auto-deliver the target's memory versus offering three sources in the same form."""
    index = {(r["benchmark"], r["task"], r["condition"]): r for r in allocations}
    if len(index) != len(allocations):
        raise ValueError("Repeated primary allocation")
    for bench in ("retail", "airline"):
        tasks = read_json(ROOT / f"protocols/studies/cohort/own-mixed-{bench}-01.json")["benchmark"]["tasks"]
        for form in FORMS:
            for reading in ("on_demand", "when-needed"):
                slots = [(index[bench, t, f"{form}__preload__own"], index[bench, t, f"{form}__{reading}__mixed"])
                         for t in tasks]
                for a, b in slots:
                    own, = json.loads(a["available_writers"])
                    pool = json.loads(b["available_writers"])
                    if not (len(set(pool)) == 3 and own in pool and a["first_pass_run"] == b["first_pass_run"]):
                        raise ValueError(f"Different source experience in {bench}/{a['task']}/{form}")
                    for row in (a, b):
                        if row["success"] and row["reader_opening_sha256"] != a["first_pass_opening_sha256"]:
                            raise ValueError(f"Different public opening in {row['reader_run']}")
                pairs = [(a, b) for a, b in slots if a["success"] and b["success"]]
                observed = [b for _, b in slots if b["worker_choices_complete"] == "True"]
                measured = [b for _, b in slots if b["item_trace_measured"] == "True"]
                def only(before, after):
                    return sum((a["success"], b["success"]) == (before, after) for a, b in pairs)
                yield dict(benchmark=bench, writing_form=form, reading_policy=reading, assigned=len(slots),
                           paired_scored=len(pairs), first_success=sum(a["first_pass_success"] == "True" for a, _ in pairs),
                           auto_success=sum(a["success"] == "True" for a, _ in pairs),
                           choice_success=sum(b["success"] == "True" for _, b in pairs),
                           auto_only=only("True", "False"), choice_only=only("False", "True"),
                           choices_observed=len(observed),
                           list_sessions=sum(int(b["emitted_memory_list"]) > 0 for b in observed),
                           get_sessions=sum(int(b["emitted_memory_get"]) > 0 for b in observed),
                           exposure_observed=len(measured),
                           sessions_with_body=sum(int(b["own_body_items_in_input"]) +
                                                  int(b["other_body_items_in_input"]) > 0 for b in measured),
                           **effort(pairs, "reader"))


def write_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=HERE)
    args = parser.parse_args()
    composition, transitions = [], []
    allocations = reader_allocations()
    for domain, group, tasks, excluded, bootstrap in selected_tasks(allocations):
        composition.extend(composition_rows(domain, group, tasks, excluded, bootstrap))
        transitions.extend(transition_rows(domain, group, tasks))
    args.out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(args.out_dir / "p6-composition.csv", composition)
    write_csv(args.out_dir / "p7-transitions.csv", transitions)
    write_csv(args.out_dir / "auto-own-vs-choice.csv", list(direct_policy_rows(allocations)))


if __name__ == "__main__":
    main()
