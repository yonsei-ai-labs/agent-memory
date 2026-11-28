"""Reproduce the descriptive tables in the November 29 policy analysis from published files."""

import csv
from collections import Counter, defaultdict
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean, median


HERE = Path(__file__).resolve().parent
WRITERS = HERE.parent / "own-mixed-writers-01"
DOMAINS = ("bank", "retail", "airline", "bfcl")
TRANSITIONS = ("both_success", "loss", "gain", "both_failure")
EFFORT = ("tokens", "customer_turns", "assistant_turns", "question_turns", "repeated_question_turns",
          "business_calls", "requests", "usd", "worker_input_tokens", "worker_output_tokens",
          "worker_cached_input_tokens", "worker_reasoning_tokens", "user_simulator_input_tokens",
          "user_simulator_output_tokens", "user_simulator_cached_input_tokens", "user_simulator_reasoning_tokens")
# Table roles in the frozen banking state analyzer (agent_memory_eval.adapters.banking_business).
BANK_AUDIT_TABLES = {"agent_discoverable_tools", "user_discoverable_tools", "user_discoverable_tool_calls",
                     "verification_history", "task_config"}


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


def grade_counts(rows):
    counts = Counter(row["success"] for row in rows)
    return {"success": counts["True"], "failure": counts["False"], "missing": counts[""]}


def effort(pairs, reference_prefix):
    """Restrict each metric to pairs with both values. An empty measurement stays missing."""
    result = {}
    for metric in EFFORT:
        differences = [Decimal(a["reader_" + metric]) - Decimal(b[reference_prefix + metric]) for a, b in pairs
                       if a["reader_" + metric] and b[reference_prefix + metric]]
        if differences:
            result[metric] = {"n": len(differences), "mean": float(mean(differences)), "median": float(median(differences))}
    return result


def discordance(pairs):
    cells = Counter((a["success"], b["success"]) for a, b in pairs)
    return {"pairs": len(pairs), "first_only": cells["True", "False"], "second_only": cells["False", "True"],
            "both_success": cells["True", "True"], "both_failure": cells["False", "False"]}


def donor_breakdown(pairs, reviews):
    groups = defaultdict(list)
    for mixed, own in pairs:
        notes = [reviews[key] for key in json.loads(mixed["available_writers"])]
        others = [note for note in notes if note["task"] != mixed["task"]]
        assert [note["task"] for note in notes] == json.loads(mixed["assigned_sources"])
        assert len(others) == 2 and mixed["other_body_items_in_input"] == "2"
        successes = sum(note["source_outcome"] == "success" for note in others)
        groups[successes].append((mixed, own))
    return {n: discordance(group) for n, group in sorted(groups.items())}


def policy_pairs(tasks, comparison, reviews):
    first, second = comparison["candidate"], comparison["control"]
    fixed, axis = comparison["fixed_policy"], comparison["varied"]
    if axis == "bank":
        arms = [f"{fixed}__{arm}" for arm in (first, second)]
    elif axis == "reading_policy":
        arms = [f"{fixed}__{arm}__{comparison['bank']}" for arm in (first, second)]
    else:
        assert axis == "writing_form"
        arms = [f"{arm}__{fixed}__{comparison['bank']}" for arm in (first, second)]
    pairs = [(cells[arms[0]], cells[arms[1]]) for cells in tasks.values()]
    pairs = [(a, b) for a, b in pairs if a["success"] and b["success"]]
    expected = comparison["official_success"]
    counts = discordance(pairs)
    assert counts["pairs"] == expected["targets_with_complete_pairs"]
    assert (counts["first_only"], counts["second_only"]) == (expected[first + "_only"], expected[second + "_only"])
    result = dict(counts, difference=expected["complete_pair_target_weighted_difference"],
                  interval=expected["shared_memory_groups"]["percentile_interval"], bounds=expected["target_weighted_bounds"])
    result["by_first_pass"] = {outcome: discordance([(a, b) for a, b in pairs if a["first_pass_success"] == outcome])
                               for outcome in ("True", "False")}
    if axis == "bank" and fixed.endswith("__preload"):
        result["mixed_minus_own_effort"] = effort(pairs, "reader_")
        result["successful_extra_sources"] = donor_breakdown(pairs, reviews)
        token_differences = {a["task"]: int(a["reader_tokens"]) - int(b["reader_tokens"]) for a, b in pairs}
        largest = max(token_differences, key=lambda t: abs(token_differences[t]))
        remaining = [v for t, v in token_differences.items() if t != largest]
        result["largest_absolute_token_difference"] = {
            "task": largest, "tokens": token_differences[largest], "mean_without_this_task": mean(remaining)}
    return " minus ".join(arms), result


def review_pairs(tasks, reviews):
    """Use only the fixed pre-reader content sample and require the own note's identity and actual exposure."""
    groups = defaultdict(list)
    for cells in tasks.values():
        for form in ("fact", "lesson"):
            shown = cells[f"{form}__preload__own"]
            lookup = cells[f"{form}__on_demand__own"]
            writers = json.loads(shown["available_writers"])
            if not writers:
                continue
            writer, = writers
            review = reviews[writer]
            assert (review["benchmark"], review["task"], review["form"]) == (shown["benchmark"], shown["task"], form)
            assert json.loads(lookup["available_writers"]) == writers
            if review["review_selection"] != "fixed":
                continue
            group = "supported" if review["assessment"] == "supported" else "mixed_or_contradicted"
            assert review["assessment"] in ("supported", "mixed", "contradicted")
            groups[group].append((shown, lookup))
    result = {}
    for group, pairs in groups.items():
        complete = [(a, b) for a, b in pairs if a["success"] and b["success"]
                    and a["own_body_items_in_input"] == "1" and b["own_body_items_in_input"] == "0"]
        result[group] = dict(discordance(complete), selected=len(pairs))
    return result


def note_lengths(rows):
    by_task = defaultdict(dict)
    for row in rows:
        assert row["outcome_first_line"] == "matches_feedback"
        by_task[row["task"]][row["form"]] = row
    differences = []
    for forms in by_task.values():
        fact, lesson = forms["fact"], forms["lesson"]
        assert fact["source_run"] == lesson["source_run"] and fact["body_sha256"] != lesson["body_sha256"]
        differences.append(int(lesson["body_characters"]) - int(fact["body_characters"]))
    return {"pairs": len(differences), "median_lesson_minus_fact_characters": median(differences)}


def describe(domain, rows, summary, reviews):
    tasks = defaultdict(dict)
    for r in rows:
        cells = tasks[r["task"]]
        assert r["condition"] not in cells
        assert r["draw"] == r["repeat"] == "1"
        cells[r["condition"]] = r
    conditions = set(summary["policies"])
    assert len(conditions) == 12 and all(set(cells) == conditions for cells in tasks.values())
    task_results = Counter()
    first_pass_groups = defaultdict(Counter)
    for cells in tasks.values():
        counts = grade_counts(cells.values())
        source_grade, = {r["first_pass_success"] for r in cells.values()}
        if source_grade:
            group = first_pass_groups[source_grade]
            group["tasks"] += 1
            group["with_at_least_one_observed_flip"] += bool(counts["failure" if source_grade == "True" else "success"])
        if counts["missing"]:
            task_results["incomplete"] += 1
        elif counts["success"] == 12:
            task_results["success_in_all_twelve"] += 1
        elif counts["failure"] == 12:
            task_results["failure_in_all_twelve"] += 1
        else:
            task_results["both_results_in_twelve"] += 1
    graded = [r for r in rows if r["success"]]
    failures = [r for r in graded if r["success"] == "False"]
    applicable = [r for r in graded if r["registered_execution_applicable"] == "True" and r["registered_call_executed"]]
    comparisons = dict(policy_pairs(tasks, c, reviews) for c in summary["contrasts"])
    assert len(comparisons) == 24
    effort_by_transition = {}
    for transition in TRANSITIONS:
        selected = [r for r in graded if r["transition"] == transition]
        assert len(selected) == summary["transitions"][transition]
        assert all(r["reader_opening_sha256"] == r["first_pass_opening_sha256"] for r in selected)
        effort_by_transition[transition] = effort([(r, r) for r in selected], "first_pass_")
    state_fields = Counter(field for r in failures for field in json.loads(r["different_state_fields"]))
    components = Counter(component for r in failures for component in json.loads(r["failure_observations"]))
    result = {
        "tasks": dict(task_results), "by_first_pass_tasks": first_pass_groups, "allocations": grade_counts(rows),
        "policies": {c: grade_counts([cells[c] for cells in tasks.values()]) for c in sorted(conditions)},
        "comparisons": comparisons, "transitions": summary["transitions"], "effort_by_transition": effort_by_transition,
        "execution": {outcome: grade_counts([r for r in applicable if r["registered_call_executed"] == outcome])
                      for outcome in ("True", "False")},
        "failure_components": components,
        "joint_failure_components": Counter(" + ".join(json.loads(r["failure_observations"])) for r in failures),
        "most_frequent_state_fields_on_failure": state_fields.most_common(5),
        "fixed_note_review": review_pairs(tasks, reviews),
    }
    if domain == "bank":
        field_groups = Counter()
        for r in failures:
            if "official_DB" in json.loads(r["failure_observations"]):
                tables = {f.split(".")[0] for f in json.loads(r["different_state_fields"])}
                if tables - BANK_AUDIT_TABLES:
                    field_groups["includes_business_table"] += 1
                elif tables:
                    field_groups["only_audit_tables"] += 1
                else:
                    field_groups["no_identified_table"] += 1
        result["state_fields_in_db_failures"] = field_groups
    if domain == "bfcl":
        result["call_requirement"] = {}
        for condition in sorted(conditions | {"first_pass"}):
            reference_arm = "lesson__preload__own" if condition == "first_pass" else condition
            field = "first_pass_success" if condition == "first_pass" else "success"
            cases = [cells[reference_arm] for cells in tasks.values()]
            result["call_requirement"][condition] = {
                label: dict(Counter(r[field] or "missing" for r in cases if r["bfcl_expected_call"] == needed))
                for needed, label in (("True", "required"), ("False", "unnecessary"))}
    return result


def main():
    summary = json.loads((HERE / "summary.json").read_bytes())
    path = HERE / "reader-allocations.csv"
    assert sha256(path.read_bytes()).hexdigest() == summary["reader_allocations_sha256"]
    rows = read_csv(path)
    reviews = {r["writer_run"]: r for r in read_csv(WRITERS / "content-review.csv")}
    notes = [r for r in read_csv(WRITERS / "writer-outcomes.csv") if r["status"] == "stored"]
    assert len(notes) == len(reviews) and all(reviews[r["writer_run"]]["body_sha256"] == r["body_sha256"] for r in notes)
    assert {r["benchmark"] for r in rows} == set(DOMAINS)
    result = {domain: describe(domain, [r for r in rows if r["benchmark"] == domain],
                               summary["benchmarks"][domain], reviews) for domain in DOMAINS}
    for domain, result_rows in result.items():
        result_rows["note_lengths"] = note_lengths([n for n in notes if n["benchmark"] == domain])
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
