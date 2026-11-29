"""Rebuild the 45-question BFCL study from local inputs and provider receipts, without model calls."""

import csv
from collections import Counter, defaultdict
from decimal import Decimal
from statistics import mean, median

from run_bfcl_five_forms import (
    ROOT,
    STUDY,
    configuration,
    file_hash,
    shared_source_hash,
    verify_receipt,
)

from agent_memory_eval.analysis.cohort_bootstrap import CohortBootstrap, interval
from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import canonical, digest
from agent_memory_eval.models.expense_ledger import read_run_reservations
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.runner.bfcl_relevance import load_inputs
from agent_memory_eval.study.bfcl_five_labels import label_one
from agent_memory_eval.study.bfcl_five_reader import read_one
from agent_memory_eval.study.bfcl_five_writers import prepare, write_one
from agent_memory_eval.study.records import read


class Replay:
    def __init__(self, folder, row, receipt, ledger):
        self.folder, self.wires = folder, receipt["wires"]
        self.attempt = row["attempt"]
        self.validation_feedback = ""
        if self.attempt > 1:
            self.validation_feedback = read(folder.parent / f"attempt-{self.attempt - 1}" / "result.json")[
                "error"
            ]
        self.index = 0
        key = "/".join([row["stage"], row["task"], row["arm"], f"attempt-{self.attempt}"])
        self.expenses = ledger.get(key, [])
        require(len(self.wires) == len(self.expenses), "Selected receipt and expense count differ")

    def __call__(self, wire):
        entry = self.wires[self.index]
        expense = self.expenses[self.index]
        self.index += 1
        request = self.folder / f"request-{self.index}.json"
        response = self.folder / f"response-{self.index}.json"
        require(
            file_hash(request) == entry["request"]
            and file_hash(response) == entry["response"]
            and read(request) == wire
            and digest(canonical(wire)) == entry["wire_sha256"] == expense["wire_sha256"],
            f"Wire replay mismatch at {request}",
        )
        recorded = read(response)
        require(
            recorded["id"] == entry["generation"]
            and expense["cost"] is not None
            and Decimal(str(recorded["usage"]["cost"])) == Decimal(expense["cost"]),
            f"Provider receipt disagrees with accounting at {response}",
        )
        return recorded


def fetch(folder, row, ledger, function):
    slot = folder / row["stage"] / row["task"] / row["arm"]
    attempt = slot / f"attempt-{row['attempt']}"
    receipt = attempt / "result.json"
    require(
        read(slot / "selected.json") == row and file_hash(receipt) == row["attempt_sha256"],
        "Incorrect selected slot",
    )
    result = row["result"]
    if result is not None:
        wrapped = read(receipt)
        require(wrapped["status"] == "completed" and wrapped["value"] == result, "Mismatched sealed output")
        if (
            result.get("missing_reason") == "candidate_writer_unavailable"
            or result.get("termination_reason") == "candidate_writer_unavailable"
        ):
            require(not wrapped["wires"], "Blocked reader sent a request")
        else:
            replay = Replay(attempt, row, wrapped, ledger)
            value = function(replay)
            require(
                value == result and replay.index == len(replay.wires),
                "Different local reconstruction: " + str(attempt),
            )
    return result


def output_csv(path, rows):
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {k: canonical(v).decode() if isinstance(v, (dict, list)) else v for k, v in row.items()}
            )


def transitions(rows):
    return {
        name: sum(r["baseline"] is a and r["success"] is b for r in rows)
        for name, a, b in (
            ("success_success", True, True),
            ("success_failure", True, False),
            ("failure_success", False, True),
            ("failure_failure", False, False),
        )
    }


def grouped_pairs(rows, bootstrap):
    n = len(rows)
    observed = [r for r in rows if type(r["free"]) is bool and type(r["select"]) is bool]
    groups = defaultdict(list)
    for r in observed:
        groups[r["group"]].append(int(r["select"]) - int(r["free"]))
    gains = sum(not r["free"] and r["select"] for r in observed)
    losses = sum(r["free"] and not r["select"] for r in observed)
    lo = sum(int(r["select"] or False) - int(r["free"] is not False) for r in rows) / n
    hi = sum(int(r["select"] is not False) - int(r["free"] or False) for r in rows) / n
    return dict(
        assigned=n,
        paired=len(observed),
        gain=gains,
        loss=losses,
        net=(gains - losses) / len(observed) if observed else None,
        missing_bounds=[lo, hi],
        **interval(bootstrap.estimates(groups), len(groups)),
    )


def analyze():
    from agent_memory_eval.contracts.core import read_json

    spec = configuration()
    folder = ROOT / "runs" / STUDY
    dest = ROOT / "artifacts/studies" / STUDY
    src = prepare(ROOT, spec)
    reg = read(folder / "registration.json")
    require(
        reg["protocol_sha256"] == file_hash(ROOT / "protocols/diagnostics" / (STUDY + ".json"))
        and reg["shared_source_sha256"] == shared_source_hash()
        and all(file_hash(ROOT / p) == v for p, v in reg["code"].items()),
        "Protocol or execution code differs",
    )
    require(
        {t: digest(canonical(row)) for t, row in src.items()} == reg["inputs"], "Different first-pass inputs"
    )
    with (ROOT / spec["roster"]["path"]).open() as stream:
        anchors = {r["target_id"]: r["registered_group_anchor"] for r in csv.DictReader(stream)}
    ledger = read_run_reservations(folder / "expenses.jsonl")
    for name, wires in ledger.items():
        attempt = folder / name
        for index, w in enumerate(wires, 1):
            require(
                digest(canonical(read(attempt / f"request-{index}.json"))) == w["wire_sha256"],
                "A billed wire differs from its recorded request",
            )
        verify_receipt(attempt, read(attempt / "result.json"))
    plan = read_json(asset_bytes(ROOT, spec["source_plan"]))
    setup = read_json(asset_bytes(ROOT, plan["benchmark"]["setup"]))
    categories = ("live_relevance", "irrelevance")
    _, empty = load_inputs(
        ROOT / ".local/benchmark-portability/bfcl-6ea5797",
        dict(setup, tasks={cat: [t for t in src if src[t]["category"] == cat] for cat in categories}),
    )
    stages = {s: read(folder / (s + "-complete.json")) for s in spec["stages"]}
    expected = lambda arms: {(t, a) for t in src for a in arms}
    for s, arms in (("write", spec["forms"]), ("relevance", ["three"]), ("read", spec["arms"])):
        rows = stages[s]
        require(
            len(rows) == len(expected(arms)) and {(r["task"], r["arm"]) for r in rows} == expected(arms),
            "Wrong assignments in " + s,
        )
    memories = {t: {} for t in src}
    memory_rows = []
    for row in stages["write"]:
        t, a = row["task"], row["arm"]
        m = fetch(folder, row, ledger, lambda call, t=t, a=a: write_one(src[t], a, spec, call))
        if m:
            memories[t][a] = m
            memory_rows.append(
                {
                    k: m.get(k)
                    for k in (
                        "task",
                        "form",
                        "source_run",
                        "source_success",
                        "title",
                        "body",
                        "item_id",
                        "version_id",
                    )
                }
            )
    labels = {}
    label_rows = []
    for row in stages["relevance"]:
        t = row["task"]
        packet = fetch(folder, row, ledger, lambda c, t=t: label_one(src[t], memories, spec, c))
        labels[t] = packet["labels"] if packet else {}
        for candidate in src[t]["pool"]:
            label_rows.append(
                dict(target=t, source=candidate, **labels[t].get(candidate, {"label": "missing"}))
            )
    results = []
    by_task = defaultdict(dict)
    for row in stages["read"]:
        t, a = row["task"], row["arm"]
        result = (
            fetch(folder, row, ledger, lambda c, t=t, a=a: read_one(src[t], a, memories, spec, c, empty))
            or {}
        )
        usage = result.get("usage", {})
        native_grade = result.get("official_components") or {}
        chosen = result.get("first_selected_source")
        label = labels[t].get(chosen, {}).get("label")
        judgments = [labels[t].get(s, {}).get("label") for s in src[t]["pool"]]
        hits = judgments.count("relevant")
        unknown = sum(x in (None, "indeterminate") for x in judgments)
        score = result.get("success")
        cell = dict(
            task=t,
            category=src[t]["category"],
            group=anchors[t],
            arm=a,
            baseline=src[t]["source_success"],
            success=score,
            termination_reason=result.get("termination_reason", row["error"]),
            chosen_source=chosen,
            chosen_own=(chosen == t) if chosen else None,
            chosen_label=label,
            eligible_relevant=hits,
            uncertain_candidates=unknown,
            body_sources=result.get("body_sources_before_decision", []),
            business_calls=result.get("business_calls"),
            list_calls=result.get("memory_list_calls"),
            get_calls=result.get("memory_get_calls"),
            baseline_tokens=src[t]["source_usage"]["total_tokens"],
            requests=result.get("requests"),
            returned_body_sources=result.get("returned_body_sources", []),
            memory_returned_version=result.get("first_selected_version_id"),
            undeclared_functions=native_grade.get("undeclared_functions"),
            missing_required_arguments=native_grade.get("missing_required"),
            **usage,
        )
        results.append(cell)
        by_task[t][a] = cell
    arm_table = {}
    for a in spec["arms"]:
        arm_table[a] = {}
        for cat in ("all", *categories):
            rr = [r for r in results if r["arm"] == a and (cat == "all" or r["category"] == cat)]
            complete = [r for r in rr if r["success"] is not None]
            arm_table[a][cat] = dict(
                assigned=len(rr),
                graded=len(complete),
                success=sum(r["success"] for r in complete),
                **transitions(rr),
                total_tokens=sum(r["total_tokens"] for r in rr if r.get("total_tokens") is not None),
                total_business_calls=sum(r["business_calls"] for r in rr if r["business_calls"] is not None),
                total_list_calls=sum(r["list_calls"] for r in rr if r["list_calls"] is not None),
                total_get_calls=sum(r["get_calls"] for r in rr if r["get_calls"] is not None),
                median_tokens=median([r["total_tokens"] for r in rr if "total_tokens" in r])
                if complete
                else None,
            )
    pairs = [
        {
            "task": t,
            "group": anchors[t],
            "category": src[t]["category"],
            "free": arms["free"]["success"],
            "select": arms["select"]["success"],
        }
        for t, arms in by_task.items()
    ]
    for pair in pairs:
        arms = by_task[pair["task"]]
        for metric in (
            "total_tokens",
            "input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "cached_input_tokens",
            "requests",
            "business_calls",
            "list_calls",
            "get_calls",
        ):
            old, new = arms["free"].get(metric), arms["select"].get(metric)
            pair["free_" + metric], pair["select_" + metric] = old, new
            pair["delta_" + metric] = None if old is None or new is None else new - old
    bootstrap = CohortBootstrap(anchors.values())
    paired = {
        cat: grouped_pairs([r for r in pairs if cat == "all" or r["category"] == cat], bootstrap)
        for cat in ("all", *categories)
    }
    selection = {}
    for cat in ("all", *categories):
        rr = [r for r in results if r["arm"] == "select" and (cat == "all" or r["category"] == cat)]
        opp = [r for r in rr if r["eligible_relevant"] > 0]
        clean = [r for r in opp if not r["uncertain_candidates"]]
        selection[cat] = {
            "assigned": len(rr),
            "body_exposed": sum(bool(r["body_sources"]) for r in rr),
            "chose_own": sum(r["chosen_own"] is True for r in rr),
            "no_relevant": sum(r["eligible_relevant"] == r["uncertain_candidates"] == 0 for r in rr),
            "indeterminate_or_missing": sum(
                r["eligible_relevant"] == 0 and r["uncertain_candidates"] > 0 for r in rr
            ),
            "opportunities": len(opp),
            "first_relevant": sum(r["chosen_label"] == "relevant" for r in opp),
            "fully_labeled_opportunities": len(clean),
            "random_reference": mean(r["eligible_relevant"] / 3 for r in clean) if clean else None,
            "random_lower": mean(r["eligible_relevant"] / 3 for r in opp) if opp else None,
            "random_upper": mean((r["eligible_relevant"] + r["uncertain_candidates"]) / 3 for r in opp)
            if opp
            else None,
            "bodies_histogram": dict(Counter(len(set(r["body_sources"])) for r in rr)),
        }
    costs = {}
    for s in spec["stages"]:
        wires = [w for seq in ledger.values() for w in seq if w["stage"] == s]
        costs[s] = {
            "requests": len(wires),
            "paid_usd": str(sum((Decimal(w["cost"]) for w in wires if w["cost"] is not None), Decimal(0))),
            "held_usd": str(sum((Decimal(w["reserved"]) for w in wires if w["cost"] is None), Decimal(0))),
        }
    summary = {
        "study": STUDY,
        "protocol_sha256": reg["protocol_sha256"],
        "native_revision": spec["cohort"]["native_revision"],
        "baseline": {
            c: {
                "assigned": sum(d["category"] == c for d in src.values()),
                "success": sum(d["source_success"] for d in src.values() if d["category"] == c),
            }
            for c in categories
        },
        "written": len(memory_rows),
        "candidate_labels": dict(Counter(r["label"] for r in label_rows)),
        "arms": arm_table,
        "select_minus_free": paired,
        "selection": selection,
        "costs": costs,
    }
    dest.mkdir(parents=True, exist_ok=True)
    output_csv(dest / "allocations.csv", results)
    output_csv(dest / "memories.csv", memory_rows)
    output_csv(dest / "candidate-labels.csv", label_rows)
    output_csv(dest / "paired.csv", pairs)
    import json

    (dest / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            {
                k: summary[k]
                for k in ("written", "candidate_labels", "selection", "select_minus_free", "costs")
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    analyze()
