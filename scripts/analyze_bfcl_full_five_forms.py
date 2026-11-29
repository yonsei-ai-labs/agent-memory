"""Rebuild the full registered BFCL cohort from the published 45 and the sealed 211-task extension."""

import argparse
import csv
import json
import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from io import StringIO
from pathlib import Path
from statistics import mean, median
from tempfile import TemporaryDirectory

from analyze_bfcl_five_forms import (
    Replay,
    fetch,
    grouped_pairs,
    output_csv,
    transitions,
)
from bfcl_five_extension_inputs import prepare_remaining
from run_bfcl_five_forms import (
    ROOT,
    configuration,
    file_hash,
    shared_source_hash,
    verify_receipt,
)

from agent_memory_eval.analysis.cohort_bootstrap import CohortBootstrap, interval
from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import ContractError, canonical, digest, read_json
from agent_memory_eval.models.expense_ledger import read_run_reservations
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.runner.bfcl_relevance import load_inputs
from agent_memory_eval.study.bfcl_five_labels import label_one
from agent_memory_eval.study.bfcl_five_reader import read_one
from agent_memory_eval.study.bfcl_five_writers import write_one
from agent_memory_eval.study.records import read

STUDY = "bfcl-five-forms-256-01"
ORIGINAL, ADDITIONAL, COMBINED = "original45", "additional211", "combined256"
CATEGORIES = ("live_relevance", "irrelevance")
STAGES = ("write", "relevance", "read")
TOKENS = (
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "total_tokens",
)
EFFORT = (*TOKENS, "requests", "business_calls", "list_calls", "get_calls")
ARRAYS = ("body_sources", "returned_body_sources", "undeclared_functions", "missing_required_arguments")
BOOLS = ("baseline", "success", "chosen_own", "free", "select", "source_success")
NOTE_FIELDS = ("task", "form", "source_run", "source_success", "title", "body", "item_id", "version_id")


@dataclass
class Wave:
    allocations: list
    labels: list
    memories: list
    costs: dict


def _typed_csv(data, *, paired=False):
    result = []
    for source in csv.DictReader(StringIO(data.decode())):
        row = {}
        for key, value in source.items():
            if value == "":
                row[key] = None
            elif key in BOOLS:
                require(value in ("True", "False"), f"Invalid published boolean in {key}")
                row[key] = value == "True"
            elif key in ARRAYS:
                row[key] = read_json(value)
            elif key in (*EFFORT, "baseline_tokens", "eligible_relevant", "uncertain_candidates") or (
                paired and key.startswith(("free_", "select_", "delta_"))
            ):
                row[key] = int(value)
            else:
                row[key] = value
        result.append(row)
    return result


def _costs(ledger):
    result = {}
    for stage in STAGES:
        wires = [w for sequence in ledger.values() for w in sequence if w["stage"] == stage]
        result[stage] = {
            "requests": len(wires),
            "paid_usd": str(sum((Decimal(w["cost"]) for w in wires if w["cost"] is not None), Decimal(0))),
            "held_usd": str(sum((Decimal(w["reserved"]) for w in wires if w["cost"] is None), Decimal(0))),
        }
    return result


def _sum_costs(rows):
    return {
        "requests": sum(row["requests"] for row in rows),
        "paid_usd": str(sum((Decimal(row["paid_usd"]) for row in rows), Decimal(0))),
        "held_usd": str(sum((Decimal(row["held_usd"]) for row in rows), Decimal(0))),
    }


def _check_subset(actual, published):
    """The published 45-case analysis is the reference for all of its original measures."""
    if isinstance(published, dict):
        for k, v in published.items():
            require(k in actual, f"Missing published measure {k}")
            _check_subset(actual[k], v)
    else:
        require(actual == published, f"Reconstruction differs from published value {published!r}")


def _original(root, frame, extension):
    refs = extension["parent_artifacts"]
    assets = {name: asset_bytes(root, ref) for name, ref in refs.items()}
    require(
        read_json(asset_bytes(root, extension["parent_protocol"])) == frame,
        "Extension and original intervention frame differ",
    )
    registration = read_json(asset_bytes(root, extension["parent_registration"]))
    require(registration["id"] == frame["id"], "Unexpected original registration")
    for ref in extension["parent_stage_seals"].values():
        asset_bytes(root, ref)
    asset_bytes(root, extension["parent_expenses"])
    costs = _costs(read_run_reservations(root / extension["parent_expenses"]["path"]))
    wave = Wave(
        _typed_csv(assets["allocations.csv"]),
        _typed_csv(assets["candidate-labels.csv"]),
        _typed_csv(assets["memories.csv"]),
        costs,
    )
    _tag(wave, ORIGINAL, frame)
    pairs = _pairs(wave.allocations)
    prior_pairs = {row["task"]: row for row in _typed_csv(assets["paired.csv"], paired=True)}
    require(
        len(prior_pairs) == len(pairs) == 45 and len(wave.allocations) == 270, "Incomplete original cohort"
    )
    for pair in pairs:
        _check_subset(pair, prior_pairs[pair["task"]])
    summary = _summarize(frame, wave, pairs)
    published = read_json(assets["summary.json"])
    for field in (
        "baseline",
        "arms",
        "select_minus_free",
        "selection",
        "costs",
        "written",
        "candidate_labels",
    ):
        _check_subset(summary[field], published[field])
    return wave, summary


def _verify_attempts(folder, row, ledger, seen, models, operation):
    """Check the selected and superseded reservations, partial HTTP receipts and rejected generations."""
    slot = folder / row["stage"] / row["task"] / row["arm"]
    model = models["grader" if row["stage"] == "relevance" else "worker"]
    for i in range(1, row["attempt"] + 1):
        attempt = slot / f"attempt-{i}"
        record = read(attempt / "result.json")
        key = str(attempt.relative_to(folder))
        verify_receipt(attempt, record)
        bills = ledger.get(key, [])
        if bills:
            require(key not in seen, "A reservation belongs to more than one allocation")
            seen.add(key)
        for j, bill in enumerate(bills, 1):
            wire = read(attempt / f"request-{j}.json")
            require(
                bill["stage"] == row["stage"]
                and bill["model"] == wire["model"] == model["id"]
                and digest(canonical(wire)) == bill["wire_sha256"],
                f"Unexpected billed input at {attempt}",
            )
            response = attempt / f"response-{j}.json"
            if not response.exists():
                response = attempt / f"error-response-{j}.json"
            raw = read(response) if response.exists() else {}
            if response.name == f"response-{j}.json":
                require(
                    raw["model"] in {model["id"], model["revision"]}
                    and raw["provider"] == model["terms"]["provider_name"],
                    f"Returned model or provider disagrees with its registration at {attempt}",
                )
            cost = (raw.get("usage") or {}).get("cost")
            require(
                (cost is None and bill["cost"] is None)
                or (
                    cost is not None
                    and bill["cost"] is not None
                    and Decimal(str(cost)) == Decimal(bill["cost"])
                ),
                f"Settled bill or outstanding reservation differs at {attempt}",
            )
        if record["status"] == "completed":
            require(
                i == row["attempt"] and len(bills) == len(record["wires"]), "Unselected completed attempt"
            )
        elif (
            row["stage"] in {"write", "relevance"} and record["wires"] and len(record["wires"]) == len(bills)
        ):
            # A provider response can be billable even when its proposed memory or evidence quotes are invalid.
            replay = Replay(attempt, dict(row, attempt=i), record, ledger)
            try:
                operation(replay)
            except ContractError as exc:
                require(
                    str(exc)[:750] == record["error"] and replay.index == len(replay.wires),
                    "Rejected provider response or retry feedback changed",
                )
            else:
                raise ContractError(f"Recorded rejection did not replay at {attempt}")
    return fetch(folder, row, ledger, operation)


def _extension(root, frame, extension):
    folder = root / "runs" / extension["id"]
    reg = read(folder / "registration.json")
    sources = prepare_remaining(root, frame, extension)
    require(
        reg["id"] == extension["id"]
        and reg["frame_id"] == frame["id"]
        and reg["protocol_sha256"] == file_hash(root / "protocols/diagnostics" / (extension["id"] + ".json"))
        and reg["shared_source_sha256"] == shared_source_hash()
        and all(file_hash(root / p) == v for p, v in reg["code"].items())
        and reg["assigned"] == extension["remaining_assignment"]
        and reg["inputs"] == {t: digest(canonical(s)) for t, s in sources.items()},
        "Extension registration, native input or code changed",
    )
    for task, source in sources.items():
        require(read(folder / "sources" / (task + ".json")) == source, "Released extension source changed")
    plan = read_json(asset_bytes(root, frame["source_plan"]))
    setup = read_json(asset_bytes(root, plan["benchmark"]["setup"]))
    _, empty = load_inputs(
        root / ".local/benchmark-portability/bfcl-6ea5797",
        dict(
            setup, tasks={cat: [t for t, s in sources.items() if s["category"] == cat] for cat in CATEGORIES}
        ),
    )
    ledger = read_run_reservations(folder / "expenses.jsonl")
    models = read(folder / "endpoints.json")
    profile = read_json(asset_bytes(root, frame["model_profile"]))
    require(
        models == read(root / "runs" / frame["id"] / "endpoints.json")
        and all(
            models[r]["terms"] == profile["endpoint_terms"][r]
            and models[r]["revision"] == profile["expected_revisions"][r]
            for r in ("worker", "grader")
        ),
        "Different registered endpoints or provider pricing in the extension",
    )
    stages = {stage: read(folder / (stage + "-complete.json")) for stage in STAGES}
    for stage, arms in (("write", frame["forms"]), ("relevance", ["three"]), ("read", frame["arms"])):
        expected = {(t, a) for t in sources for a in arms}
        require(
            len(stages[stage]) == len(expected) == reg["assigned"][stage]
            and all(r["stage"] == stage for r in stages[stage])
            and {(r["task"], r["arm"]) for r in stages[stage]} == expected,
            "Unexpected extension assignments",
        )
    seen, notes, labels = set(), defaultdict(dict), {}
    wave = Wave([], [], [], _costs(ledger))
    for row in stages["write"]:
        task, form = row["task"], row["arm"]
        note = _verify_attempts(
            folder,
            row,
            ledger,
            seen,
            models,
            lambda call, task=task, form=form: write_one(sources[task], form, frame, call),
        )
        if note is not None:
            notes[task][form] = note
            wave.memories.append({field: note[field] for field in NOTE_FIELDS})
    for row in stages["relevance"]:
        task = row["task"]
        packet = _verify_attempts(
            folder,
            row,
            ledger,
            seen,
            models,
            lambda call, task=task: label_one(sources[task], notes, frame, call),
        )
        labels[task] = packet["labels"] if packet else {}
        pool = sources[task]["pool"]
        require(
            bool(packet and packet.get("missing_reason") == "candidate_writer_unavailable")
            == any(frame["selection_form"] not in notes[t] for t in pool),
            "Blocked candidate judgment disagrees with the available writer results",
        )
        require(
            not labels[task] or labels[task].keys() == set(pool), "Candidate judgments cover a different pool"
        )
        for candidate in pool:
            wave.labels.append(
                dict(target=task, source=candidate, **labels[task].get(candidate, {"label": "missing"}))
            )
    for row in stages["read"]:
        task, arm = row["task"], row["arm"]
        source = sources[task]
        result = (
            _verify_attempts(
                folder,
                row,
                ledger,
                seen,
                models,
                lambda call, source=source, arm=arm: read_one(source, arm, notes, frame, call, empty),
            )
            or {}
        )
        available = (
            all(frame["selection_form"] in notes[t] for t in source["pool"])
            if arm == "select"
            else arm in notes[task]
        )
        require(
            (result.get("termination_reason") == "candidate_writer_unavailable") == (not available),
            "Blocked reader disagrees with the available writer results",
        )
        chosen = result.get("first_selected_source")
        grades = result.get("official_components") or {}
        judgments = [labels[task].get(k, {}).get("label") for k in source["pool"]]
        wave.allocations.append(
            dict(
                task=task,
                category=source["category"],
                group=source["group"],
                arm=arm,
                baseline=source["source_success"],
                success=result.get("success"),
                termination_reason=result.get("termination_reason", row["error"]),
                chosen_source=chosen,
                chosen_own=(chosen == task) if chosen else None,
                chosen_label=labels[task].get(chosen, {}).get("label"),
                eligible_relevant=judgments.count("relevant"),
                uncertain_candidates=sum(v in (None, "indeterminate") for v in judgments),
                body_sources=result.get("body_sources_before_decision", []),
                business_calls=result.get("business_calls"),
                list_calls=result.get("memory_list_calls"),
                get_calls=result.get("memory_get_calls"),
                baseline_tokens=source["source_usage"]["total_tokens"],
                requests=result.get("requests"),
                returned_body_sources=result.get("returned_body_sources", []),
                memory_returned_version=result.get("first_selected_version_id"),
                undeclared_functions=grades.get("undeclared_functions"),
                missing_required_arguments=grades.get("missing_required"),
                **result.get("usage", {}),
            )
        )
    require(seen == ledger.keys(), "Extension has unassigned paid or pending reservations")
    _tag(wave, ADDITIONAL, frame)
    return wave


def _tag(wave, phase, frame):
    by_task = {r["task"]: (r["category"], r["group"], r["baseline"]) for r in wave.allocations}
    allocations = {(r["task"], r["arm"]) for r in wave.allocations}
    require(
        len(allocations) == len(wave.allocations)
        and allocations == {(t, a) for t in by_task for a in frame["arms"]},
        "Unbalanced policy assignments",
    )
    catalog = {(r["task"], r["form"]): r for r in wave.memories}
    require(len(catalog) == len(wave.memories), "Duplicate memory version for a source and form")
    labels = defaultdict(dict)
    for row in wave.labels:
        target, source = row["target"], row["source"]
        require(
            source in by_task
            and by_task[source][1] == by_task[target][1]
            and source not in labels[target]
            and row["label"] in {"relevant", "unrelated", "indeterminate", "missing"},
            "Wrong candidate group, duplicate source or unexpected label",
        )
        labels[target][source] = row["label"]
        note = catalog.get((source, frame["selection_form"]))
        if row.get("version_id"):
            require(
                note and row["item_id"] == note["item_id"] and row["version_id"] == note["version_id"],
                "Candidate label belongs to a different writer",
            )
        row.update(
            phase=phase,
            category=by_task[target][0],
            group=by_task[target][1],
            assigned_version_id=note["version_id"] if note else None,
        )
    classified = {
        t: all(v in {"relevant", "unrelated"} for v in scores.values()) for t, scores in labels.items()
    }
    for row in wave.allocations:
        t = row["task"]
        scores = labels[t]
        require(
            len(scores) == frame["candidate_count"]
            and t in scores
            and (row["category"], row["group"], row["baseline"]) == by_task[t]
            and row["eligible_relevant"] == list(scores.values()).count("relevant")
            and row["uncertain_candidates"] == sum(v in {"indeterminate", "missing"} for v in scores.values())
            and (not row["chosen_source"] or row["chosen_source"] in scores),
            "Wrong allocation-to-label binding",
        )
        row.update(phase=phase, fully_classified=classified[t])
    for row in wave.labels:
        row["fully_classified"] = classified[row["target"]]
    for row in wave.memories:
        t = row["task"]
        require(row["source_success"] is by_task[t][2], "Writer and original first-pass outcomes differ")
        row.update(phase=phase, category=by_task[t][0], group=by_task[t][1])


def _pairs(allocations):
    tasks = defaultdict(dict)
    for r in allocations:
        tasks[r["task"]][r["arm"]] = r
    pairs = []
    for task, arms in sorted(tasks.items()):
        a, b = arms["free"], arms["select"]
        pair = {
            "task": task,
            "phase": a["phase"],
            "category": a["category"],
            "group": a["group"],
            "baseline": a["baseline"],
            "free": a["success"],
            "select": b["success"],
            "fully_classified": b["fully_classified"],
        }
        for k in EFFORT:
            old, new = a.get(k), b.get(k)
            pair["free_" + k], pair["select_" + k] = old, new
            pair["delta_" + k] = new - old if old is not None and new is not None else None
        pairs.append(pair)
    return pairs


def _effort(rows, prefix=""):
    result = {}
    for k in EFFORT:
        values = [r[prefix + k] for r in rows if r.get(prefix + k) is not None]
        result[k] = {
            "observed": len(values),
            "total": sum(values),
            "median": median(values) if values else None,
        }
    return result


def _arm_summary(rows, bootstrap):
    graded = [r for r in rows if type(r["success"]) is bool]
    groups = defaultdict(list)
    for r in graded:
        groups[r["group"]].append(int(r["success"]) - int(r["baseline"]))
    measures = _effort(rows)
    return dict(
        assigned=len(rows),
        graded=len(graded),
        success=sum(r["success"] for r in graded),
        failure=sum(not r["success"] for r in graded),
        missing=len(rows) - len(graded),
        **transitions(rows),
        total_tokens=measures["total_tokens"]["total"],
        median_tokens=measures["total_tokens"]["median"],
        total_business_calls=measures["business_calls"]["total"],
        total_list_calls=measures["list_calls"]["total"],
        total_get_calls=measures["get_calls"]["total"],
        effort=measures,
        versus_baseline=dict(
            observed_groups=len(groups),
            net=mean(d for g in groups.values() for d in g) if graded else None,
            **interval(bootstrap.estimates(groups), len(groups)),
        ),
    )


def _selection(rows):
    opp = [r for r in rows if r["eligible_relevant"] > 0]
    clean = [r for r in opp if r["fully_classified"]]
    return {
        "assigned": len(rows),
        "body_exposed": sum(bool(r["body_sources"]) for r in rows),
        "chose_own": sum(r["chosen_own"] is True for r in rows),
        "first_selected": sum(bool(r["chosen_source"]) for r in rows),
        "body_returned": sum(bool(r["returned_body_sources"]) for r in rows),
        "no_relevant": sum(r["eligible_relevant"] == r["uncertain_candidates"] == 0 for r in rows),
        "indeterminate_or_missing": sum(
            r["eligible_relevant"] == 0 < r["uncertain_candidates"] for r in rows
        ),
        "fully_classified": sum(r["fully_classified"] for r in rows),
        "opportunities": len(opp),
        "first_relevant": sum(r["chosen_label"] == "relevant" for r in opp),
        "fully_labeled_opportunities": len(clean),
        "fully_labeled_first_relevant": sum(r["chosen_label"] == "relevant" for r in clean),
        "random_reference": mean(r["eligible_relevant"] / 3 for r in clean) if clean else None,
        "random_lower": mean(r["eligible_relevant"] / 3 for r in opp) if opp else None,
        "random_upper": mean((r["eligible_relevant"] + r["uncertain_candidates"]) / 3 for r in opp)
        if opp
        else None,
        "bodies_histogram": dict(sorted(Counter(str(len(set(r["body_sources"]))) for r in rows).items())),
    }


def _summarize(frame, wave, pairs):
    bootstrap = CohortBootstrap(r["group"] for r in pairs)
    require(
        bootstrap.seed == frame["uncertainty"]["seed"]
        and bootstrap.repetitions == frame["uncertainty"]["draws"],
        "Bootstrap differs from registered design",
    )
    table = {a: {} for a in frame["arms"]}
    baseline, selection, contrasts, effort = {}, {}, {}, {}
    for cat in ("all", *CATEGORIES):
        cells = [r for r in wave.allocations if cat == "all" or r["category"] == cat]
        group_pairs = [r for r in pairs if cat == "all" or r["category"] == cat]
        baseline[cat] = {
            "assigned": len(group_pairs),
            "success": sum(r["baseline"] for r in group_pairs),
            "failure": sum(not r["baseline"] for r in group_pairs),
        }
        for arm, categories in table.items():
            categories[cat] = _arm_summary([r for r in cells if r["arm"] == arm], bootstrap)
        selection[cat] = _selection([r for r in cells if r["arm"] == "select"])
        contrasts[cat] = (
            grouped_pairs(group_pairs, bootstrap)
            if group_pairs
            else {
                "assigned": 0,
                "paired": 0,
                "gain": 0,
                "loss": 0,
                "net": None,
                "missing_bounds": None,
                "resamples_with_estimate": 0,
                "percentile_interval": None,
            }
        )
        effort[cat] = _effort(group_pairs, "delta_")
    return {
        "tasks": len(pairs),
        "groups": len(bootstrap.groups),
        "baseline": baseline,
        "written": len(wave.memories),
        "candidate_labels": dict(Counter(r["label"] for r in wave.labels)),
        "arms": table,
        "select_minus_free": contrasts,
        "select_minus_free_effort": effort,
        "selection": selection,
        "uncertainty": bootstrap.design(),
        "costs": dict(wave.costs, total=_sum_costs(wave.costs.values())),
    }


def _publish(root, wave, pairs, summary):
    dest = root / "artifacts/studies" / STUDY
    dest.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest) as temporary:
        stage = Path(temporary)
        for filename, rows in (
            ("allocations.csv", wave.allocations),
            ("candidate-labels.csv", wave.labels),
            ("paired.csv", pairs),
            ("memories.csv", wave.memories),
        ):
            output_csv(stage / filename, rows)
        (stage / "summary.json").write_text(
            json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8"
        )
        for candidate in stage.iterdir():
            target = dest / candidate.name
            require(
                not target.exists() or file_hash(target) == file_hash(candidate),
                f"Existing full-cohort result differs at {target}",
            )
        for candidate in sorted(stage.iterdir(), key=lambda p: p.name == "summary.json"):
            if not (dest / candidate.name).exists():
                os.link(candidate, dest / candidate.name)


def analyze(*, check_original=False):
    frame = configuration()
    if check_original:
        extension = read(ROOT / "protocols/diagnostics" / (STUDY + ".json"))
    else:
        from run_bfcl_full_five_forms import extension_configuration

        extension = extension_configuration()
    prior, original_summary = _original(ROOT, frame, extension)
    require(original_summary["groups"] == 15, "Wrong original roster")
    if check_original:
        return {ORIGINAL: original_summary}
    rest = _extension(ROOT, frame, extension)
    original_tasks = {r["task"] for r in prior.allocations}
    new_tasks = {r["task"] for r in rest.allocations}
    require(
        len(new_tasks) == extension["remaining_tasks"]
        and original_tasks.isdisjoint(new_tasks)
        and len(original_tasks | new_tasks) == extension["combined_tasks"]
        and {r["group"] for r in prior.allocations}.isdisjoint(r["group"] for r in rest.allocations),
        "Overlapping tasks or split historical memory groups",
    )
    combined = Wave(
        prior.allocations + rest.allocations,
        prior.labels + rest.labels,
        prior.memories + rest.memories,
        {s: _sum_costs([prior.costs[s], rest.costs[s]]) for s in STAGES},
    )
    pairs = _pairs(combined.allocations)
    reports = {
        ORIGINAL: original_summary,
        ADDITIONAL: _summarize(frame, rest, _pairs(rest.allocations)),
        COMBINED: _summarize(frame, combined, pairs),
    }
    full = reports[COMBINED]
    require(
        full["groups"] == 85
        and full["baseline"]["live_relevance"]["assigned"] == 16
        and full["baseline"]["irrelevance"]["assigned"] == 240,
        "Different full original BFCL cohort",
    )
    summary = {
        "study": STUDY,
        "coverage": "all_256_original_registered_bfcl_relevance_tasks",
        "official_metric": "bfcl.relevance.call_presence/v1",
        "cost_scope": "All registered writing, labeling and reader attempts, including retries.",
        "native_revision": frame["cohort"]["native_revision"],
        "protocol_sha256": file_hash(ROOT / "protocols/diagnostics" / (STUDY + ".json")),
        "parent_protocol_sha256": extension["parent_protocol"]["sha256"],
        "phases": reports,
    }
    _publish(ROOT, combined, pairs, summary)
    return reports


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-original", action="store_true", help="Verify the published 45 without writing files."
    )
    tables = analyze(check_original=parser.parse_args().check_original)
    print(
        json.dumps(
            {
                phase: {k: r[k] for k in ("tasks", "groups", "select_minus_free", "costs")}
                for phase, r in tables.items()
            },
            indent=2,
        )
    )
