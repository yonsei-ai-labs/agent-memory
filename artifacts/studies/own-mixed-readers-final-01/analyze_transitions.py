"""Rebuild the transition diagnosis from published rows. Run --help for the optional native extract."""

import argparse
import csv
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
from statistics import median
import sys

from agent_memory_eval.analysis.cohort_bootstrap import CohortBootstrap, interval
from analyze_policy_results import DOMAINS, HERE, TRANSITIONS, read_csv


STATE_COLUMNS = ("benchmark", "task", "first_pass_run", "state_status", "official_db_match",
                 "registered_call_executed", "different_state_fields")
STATES = HERE / "first-pass-state-fields.csv"
ROUND1 = HERE.parent / "own-mixed-round1"
GRADE = {"True": "success", "False": "failure", "": "missing"}
OUTCOMES = {"success": ("both_success", "loss"), "failure": ("gain", "both_failure")}


def extract_states(root, summary):
    """Reduce the three hash-pinned native archives to one baseline per task."""
    from agent_memory_eval.study.transfer_baselines import outcome

    writer = csv.DictWriter(sys.stdout, fieldnames=STATE_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for domain in ("bank", "retail", "airline"):
        ref = summary["inputs"][domain]["rows"]
        path, = root.rglob(ref["file"])
        raw = path.read_bytes()
        assert sha256(raw).hexdigest() == ref["sha256"]
        by_task = {}
        for row in json.loads(raw)["rows"]:
            baseline, = row["target_baselines"]
            state = baseline.get("state_diagnostics") or {}
            fields = sorted({entity["table"] + "." + field
                             for key in ("target_entities", "additional_entities")
                             for entity in state.get(key, []) for field in entity.get("different_fields", [])})
            record = dict(benchmark=domain, task=row["task"], first_pass_run=baseline["run"],
                          state_status=state.get("status"), official_db_match=state.get("official_db_match"),
                          registered_call_executed=outcome(baseline, "registered_call_executed", row["decision_rule"]),
                          different_state_fields=json.dumps(fields, separators=(",", ":")))
            assert record == by_task.setdefault(row["task"], record)
        writer.writerows(by_task[task] for task in sorted(by_task))


def exposure(row):
    assert row["item_trace_measured"] == row["worker_choices_complete"] == row["cutoff_measured"] == "True"
    if row["reading_policy"] == "preload":
        assert row["own_body_items_before_decision"] == "1"
        assert row["other_body_items_before_decision"] == ("2" if row["bank"] == "mixed" else "0")
        return "shown"
    assert all(row[f"{who}_{what}_items_in_input"] == "0" for who in ("own", "other") for what in ("title", "body"))
    return "unseen"


def task_patterns(tasks):
    frequency = defaultdict(Counter)
    observed_flips = defaultdict(Counter)
    equivalent = defaultdict(Counter)
    opposite_results = []
    for task, cells in tasks.items():
        first, = {r["first_pass_success"] for r in cells}
        if not first:
            assert all(not r["success"] for r in cells)
            continue
        graded = [r for r in cells if r["success"]]
        flips = [r for r in graded if first != r["success"]]
        source = GRADE[first]
        if len(graded) == 12:
            frequency[source][str(len(flips))] += 1
            shown_wins = sum(r["success"] == "True" for r in cells if r["reading_policy"] == "preload")
            unseen_wins = sum(r["success"] == "True" for r in cells if r["reading_policy"] != "preload")
            if (shown_wins, unseen_wins) in {(4, 0), (0, 8)}:
                opposite_results.append(dict(task=task, first=source, shown=shown_wins, unseen=unseen_wins))
        else:
            frequency[source]["incomplete"] += 1
        venues = {exposure(r) for r in flips}
        observed_flips[source]["+".join(sorted(venues)) or "none"] += 1
        for mode in ("on_demand", "when-needed"):
            group = [r for r in cells if r["reading_policy"] == mode]
            assert len(group) == 4
            if not all(r["success"] and exposure(r) == "unseen" and
                       r["emitted_memory_list"] == r["emitted_memory_get"] == "0" for r in group):
                continue
            hashes = {r["first_worker_sha256"] for r in group}
            if len(hashes) == 1 and "" not in hashes:
                out = equivalent[source]
                out["groups"] += 1
                out["pairs"] += 6
                out["discordant_pairs"] += sum(a["success"] != b["success"] for a, b in combinations(group, 2))
    return dict(flip_frequency=frequency, observed_flip_exposure=observed_flips, identical_optional=equivalent,
                all_shown_opposite_to_all_unseen=opposite_results)


def policy_axes(tasks, design):
    """Equal task means within source outcome. For missing bounds keep every known-source task."""
    bootstrap = CohortBootstrap(design["groups"])
    assert bootstrap.design() == design
    result = {}
    for axis, field, candidate, expected_sizes in (
        ("reading_policy", "reading_policy", "preload", (4, 8)),
        ("optional_guidance", "reading_policy", "when-needed", (4, 4)),
        ("writing_form", "writing_form", "lesson", (2, 2)),
        ("bank", "bank", "mixed", (2, 2)),
    ):
        strata = {}
        for first in ("True", "False"):
            grouped = defaultdict(list)
            observed_totals = Counter()
            bounds = []
            for cells in tasks.values():
                if cells[0]["first_pass_success"] != first:
                    continue
                relevant = cells
                if axis == "optional_guidance":
                    relevant = [r for r in cells if r["reading_policy"] != "preload"]
                elif axis != "reading_policy":
                    relevant = [r for r in cells if r["reading_policy"] == "preload"]
                a = [r["success"] for r in relevant if r[field] == candidate]
                b = [r["success"] for r in relevant if r[field] != candidate]
                assert (len(a), len(b)) == expected_sizes
                wins_a, wins_b = a.count("True"), b.count("True")
                low = wins_a / len(a) - (wins_b + b.count("")) / len(b)
                high = (wins_a + a.count("")) / len(a) - wins_b / len(b)
                bounds.append((low, high))
                if "" not in a and "" not in b:
                    group, = {r["memory_group"] for r in cells}
                    assert group in bootstrap.groups and low == high
                    grouped[group].append(low)
                    observed_totals.update(tasks=1, candidate_success=wins_a, candidate_n=len(a),
                                           control_success=wins_b, control_n=len(b))
            n = observed_totals["tasks"]
            strata[GRADE[first]] = dict(
                complete=observed_totals, registered_tasks=len(bounds), observed_groups=len(grouped),
                difference=sum(map(sum, grouped.values())) / n,
                missing_bounds=[sum(limits) / len(bounds) for limits in zip(*bounds)],
                **interval(bootstrap.estimates(grouped), len(grouped)),
            )
        result[axis] = strata
    return result


def efficiency(rows):
    movements = Counter()
    for r in rows:
        tokens, calls = (int(r["reader_" + k]) - int(r["first_pass_" + k]) for k in ("tokens", "business_calls"))
        if tokens == calls == 0:
            relation = "unchanged"
        elif tokens <= 0 and calls <= 0:
            relation = "both_nonincreasing"
        elif tokens >= 0 and calls >= 0:
            relation = "both_nondecreasing"
        else:
            relation = "opposite_directions"
        movements[relation] += 1
    differences = {}
    for metric in ("tokens", "business_calls", "customer_turns", "question_turns"):
        values = [int(r["reader_" + metric]) - int(r["first_pass_" + metric]) for r in rows
                  if r["reader_" + metric] and r["first_pass_" + metric]]
        if values:
            differences[metric] = dict(n=len(values), decreased=sum(v < 0 for v in values),
                                       equal=sum(v == 0 for v in values), increased=sum(v > 0 for v in values),
                                       median=median(values))
    return dict(tokens_and_calls=movements, differences=differences)


def set_change(source, reader):
    if source == reader:
        return "same"
    if reader < source:
        return "subset"
    if reader > source:
        return "superset"
    return "exchanged"


def diagnostics(rows, sources, states):
    actions = Counter()
    causes = Counter()
    prior_causes = Counter()
    field_sets = Counter()
    field_frequency = Counter()
    call_required = Counter()
    cause_pairs = Counter()
    for r in rows:
        source = sources[r["task"]]
        state = states.get(r["task"])
        if state and state["registered_call_executed"] and r["registered_call_executed"]:
            actions[GRADE[state["registered_call_executed"]] + "_to_" + GRADE[r["registered_call_executed"]]] += 1
        if r["benchmark"] == "bfcl":
            call_required["required" if r["bfcl_expected_call"] == "True" else "unnecessary"] += 1
            continue
        prior = set(filter(None, source["failed_reward_components"].split("|")))
        later = {v.removeprefix("official_") for v in json.loads(r["failure_observations"])}
        if r["success"] == "False":
            causes["+".join(sorted(later))] += 1
        if r["first_pass_success"] == "False":
            prior_causes["+".join(sorted(prior)) or source["termination"]] += 1
        if r["transition"] == "both_failure":
            if prior and later and "failure_without_identified_component" not in later:
                cause_pairs[set_change(prior, later)] += 1
            else:
                cause_pairs["unmeasured"] += 1
            if state["official_db_match"] == r["official_db_match"] == "False":
                before = set(json.loads(state["different_state_fields"]))
                after = set(json.loads(r["different_state_fields"]))
                if before and after:
                    field_sets[set_change(before, after)] += 1
                    field_frequency.update(before & after)
                else:
                    field_sets["fields_unidentified"] += 1
    return dict(execution=actions, reader_failure=causes, source_failure=prior_causes, bfcl_requirement=call_required,
                failed_components_change=cause_pairs, db_fields_change=field_sets,
                repeated_db_fields=sorted(field_frequency.items(), key=lambda pair: (-pair[1], pair[0]))[:8])


def analyze(domain, rows, sources, states, summary):
    tasks = defaultdict(list)
    policies = defaultdict(Counter)
    transitions = defaultdict(list)
    venues = defaultdict(Counter)
    for r in rows:
        tasks[r["task"]].append(r)
        s = sources[r["task"]]
        assert GRADE[r["first_pass_success"]] == s["final_result"] and r["first_pass_run"] == s["final_run"]
        if domain != "bfcl":
            assert states[r["task"]]["first_pass_run"] == r["first_pass_run"]
        src = GRADE[r["first_pass_success"]]
        if not r["success"]:
            assert r["transition"] == "missing"
            policies[r["condition"]]["missing_after_" + src] += 1
            continue
        assert r["reader_opening_sha256"] and r["reader_opening_sha256"] == r["first_pass_opening_sha256"]
        success_cell, failure_cell = OUTCOMES[src]
        observed = success_cell if r["success"] == "True" else failure_cell
        assert observed == r["transition"]
        policies[r["condition"]][observed] += 1
        transitions[observed].append(r)
        venues[observed][exposure(r)] += 1
    assert len(policies) == 12 and all({r["condition"] for r in group} == policies.keys()
                                       and len(group) == 12 for group in tasks.values())
    assert set(tasks) == set(sources)
    assert {k: len(v) for k, v in transitions.items()} == {k: summary["transitions"][k] for k in TRANSITIONS}
    return dict(tasks=task_patterns(tasks), policies=policies, exposure=venues,
                unique_tasks_by_transition={k: len({r["task"] for r in v}) for k, v in transitions.items()},
                source_stratified_policy_differences=policy_axes(tasks, summary["shared_memory_bootstrap"]),
                efficiency={k: efficiency(v) for k, v in transitions.items()},
                diagnostics={k: diagnostics(v, sources, states) for k, v in transitions.items()})


def draw_delivery(result, path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.family"] = ["WenQuanYi Zen Hei", "DejaVu Sans"]
    fig, ax = plt.subplots(figsize=(8.6, 4.6))
    fig.subplots_adjust(left=.22, right=.97, bottom=.19, top=.83)
    ticks, labels = [], []
    for pos, (domain, name) in enumerate(zip(DOMAINS, ("뱅킹", "리테일", "항공", "BFCL"))):
        for source, label, offset, color, marker in (
            ("success", "유지", -.17, "#21568a", "o"), ("failure", "회복", .17, "#a54724", "s")
        ):
            cell = result[domain]["source_stratified_policy_differences"]["reading_policy"][source]
            estimate = 100 * cell["difference"]
            low, high = [100 * v for v in cell["percentile_interval"]]
            y = pos + offset
            ax.errorbar(estimate, y, xerr=[[estimate - low], [high - estimate]], fmt=marker,
                        color=color, linewidth=2, capsize=4, markersize=7, zorder=3)
            ticks.append(y)
            labels.append(f"{name}  {label}  ({cell['complete']['tasks']})")
    ax.set_yticks(ticks, labels)
    ax.invert_yaxis()
    ax.set_ylim(3.45, -.45)
    ax.set_xlim(-40, 65)
    ax.set_xticks(range(-40, 61, 10))
    ax.axvline(0, color="#414b55", linewidth=1)
    ax.set_axisbelow(True)
    ax.grid(axis="x", color="#dce2e6", linewidth=.7)
    ax.spines[["left", "right", "top"]].set_visible(False)
    ax.tick_params(axis="y", length=0, pad=8)
    ax.set_xlabel("2회차 성공률 차이 (%p)     시작 제공 − 선택 조회", labelpad=9)
    fig.text(.05, .93, "메모를 시작에 제공했을 때 성공 유지와 실패 회복은 어떻게 달라졌나", fontsize=15)
    fig.text(.05, .865, "점은 같은 과제 안의 평균 차이, 선은 95% 구간, 괄호는 열두 조건이 모두 채점된 과제 수", fontsize=10)
    fig.savefig(path, dpi=170, facecolor="white")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--extract-states", type=Path, metavar="NATIVE_ROWS_DIRECTORY",
                        help="write the baseline CSV from the frozen native row archives to stdout")
    output.add_argument("--plot-delivery", type=Path, metavar="PNG",
                        help="render the source-stratified delivery figure (requires matplotlib)")
    args = parser.parse_args()
    summary = json.loads((HERE / "summary.json").read_bytes())
    if args.extract_states:
        extract_states(args.extract_states, summary)
        return
    allocations = HERE / "reader-allocations.csv"
    assert sha256(allocations.read_bytes()).hexdigest() == summary["reader_allocations_sha256"]
    readers = read_csv(allocations)
    sources = read_csv(ROUND1 / "writer-input-review.csv")
    states = read_csv(STATES)
    result = {}
    for domain in DOMAINS:
        src = {r["task"]: r for r in sources if r["benchmark"] == domain}
        fields = {r["task"]: r for r in states if r["benchmark"] == domain}
        assert set(fields) == (set() if domain == "bfcl" else set(src))
        result[domain] = analyze(domain, [r for r in readers if r["benchmark"] == domain],
                                 src, fields, summary["benchmarks"][domain])
    if args.plot_delivery:
        draw_delivery(result, args.plot_delivery)
        return
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
