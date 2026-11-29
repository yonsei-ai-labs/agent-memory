"""Replay failed BFCL relevance packets from the two waves before combining their per-memory labels."""

import argparse
from collections import Counter

from scripts.run_bfcl_five_forms import ROOT, STUDY, file_hash, seal, verify_receipt

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import ContractError, canonical, digest, read_json
from agent_memory_eval.recording.assets import asset_bytes
from agent_memory_eval.study.bfcl_five_labels import _ALIASES, label_one
from agent_memory_eval.study.cohort import pool_sources
from agent_memory_eval.study.five_form_relevance import _candidate
from agent_memory_eval.study.records import read


FULL = "bfcl-five-forms-256-01"
VALUES = ("relevant", "unrelated", "indeterminate")
LABEL_MODULE = "src/agent_memory_eval/study/bfcl_five_labels.py"


def ref(path):
    return {"path": str(path.relative_to(ROOT)), "sha256": file_hash(path)}


def selected(base, row):
    folder = base / row["stage"] / row["task"] / row["arm"]
    chosen = folder / f"attempt-{row['attempt']}" / "result.json"
    require(read(folder / "selected.json") == row and file_hash(chosen) == row["attempt_sha256"],
            f"Selected attempt differs for {folder}")
    receipt = read(chosen)
    require(receipt.get("value") == row["result"] and receipt.get("error") == row["error"],
            f"Selected value differs from its receipt at {folder}")
    return folder


def submitted_rows(response):
    """Recover unambiguous aliases only from one parseable assistant JSON answer."""
    try:
        choice, = response["choices"]
        message = choice["message"]
        if (choice["finish_reason"] not in {"stop", "length"} or message["role"] != "assistant"
                or message.get("tool_calls") or message.get("refusal") or not isinstance(message["content"], str)):
            return {}
        rows = read_json(message["content"])
        return rows if isinstance(rows, dict) else {}
    except (TypeError, ValueError, KeyError):
        return {}


def inspect_attempt(folder, record, data, memories, frame, endpoint, number, feedback):
    verify_receipt(folder, record)
    evidence = {"attempt": number, "result": ref(folder / "result.json"), "original_error": record.get("error"),
                "recorded_files": record.get("partial_files", {})}
    if not record["wires"]:
        return evidence, {}
    require(len(record["wires"]) == 1, "A prospective grader attempt has one model call")
    request, response = read(folder / "request-1.json"), read(folder / "response-1.json")
    require(response.get("provider") == endpoint["terms"]["provider_name"]
            and response.get("model") in {endpoint["id"], endpoint["revision"]}
            and record["wires"][0]["generation"] == response.get("id"), "Unregistered grader response")

    def replay(expected):
        require(request == expected, "Saved request differs from the registered blind grader wire")
        return response

    replay.attempt, replay.validation_feedback = number, feedback
    try:
        label_one(data, memories, frame, replay)
    except ContractError as exc:
        require(str(exc) == record["error"], f"Original grader rejection did not replay at {folder}")
    else:
        raise ContractError(f"Previously rejected grader packet passed at {folder}")

    packet = read_json(request["messages"][1]["content"])
    evidence.update(request=ref(folder / "request-1.json"), response=ref(folder / "response-1.json"),
                    packet_sha256=digest(canonical(packet)))
    submitted = submitted_rows(response)
    checked = {}
    for alias in _ALIASES:
        if alias not in submitted:
            continue
        entry = submitted[alias]
        result = {"attempt": number, "entry_sha256": digest(canonical(entry)),
                  "submitted_basis": entry.get("basis") if isinstance(entry, dict) else None}
        try:
            result["witness"] = _candidate(alias, entry, packet)
        except ContractError as exc:
            result["validation_error"] = str(exc)
        checked[alias] = result
    return evidence, checked


def consensus(attempts):
    labels = [entry["witness"]["label"] for entry in attempts if "witness" in entry]
    if not labels:
        return {"valid_attempts": 0, "agreement": "no_valid_attempt", "secondary_label": None}
    unanimous = len(set(labels)) == 1
    return {"valid_attempts": len(labels), "agreement": "unanimous" if unanimous else "conflicting",
            "secondary_label": labels[0] if unanimous else None}


def failed_packet(base, row, folder, input_hash, writers, frame, plan, endpoint):
    task = row["task"]
    source_file = base / "sources" / f"{task}.json"
    data = read(source_file)
    require(digest(canonical(data)) == input_hash and data["task"] == task
            and data["pool"] == pool_sources(plan, task) and len(set(data["pool"])) == 3,
            f"Registered source or candidate pool differs for {task}")
    order = sorted(data["pool"], key=lambda s: (digest(canonical([frame["id"], "blind-bfcl-v1", task, s])), s))
    candidates, memories = {}, {}
    for alias, source in zip(_ALIASES, order, strict=True):
        writer = writers[source]
        writer_selection = selected(base, writer) / "selected.json"
        item = writer["result"]
        if item is not None:
            require(item["task"] == source and item["form"] == "free", "Wrong writer item")
            memories[source] = {"free": item}
        candidates[alias] = {"source": source, "item_id": item["item_id"] if item else None,
                             "version_id": item["version_id"] if item else None,
                             "writer_selection": ref(writer_selection), "attempts": []}
    missing_reason = (row["result"] or {}).get("missing_reason")
    require((len(memories) != len(order)) == (missing_reason == "candidate_writer_unavailable"),
            f"Writer availability differs from the frozen allocation for {task}")
    feedback, receipts = "", []
    for number in range(1, row["attempt"] + 1):
        attempt = folder / f"attempt-{number}"
        record = read(attempt / "result.json")
        require(record["status"] == "error" or (missing_reason and not record["wires"]),
                f"Unexpected complete three-alias response for {task}")
        evidence, checked = inspect_attempt(attempt, record, data, memories, frame, endpoint, number, feedback)
        receipts.append(evidence)
        feedback = record.get("error") or ""
        for alias in _ALIASES:
            candidates[alias]["attempts"].append(checked.get(alias, {"attempt": number, "unavailable": True}))
    for candidate in candidates.values():
        candidate.update(consensus(candidate["attempts"]))
    return {"wave": base.name, "primary_error": row["error"], "primary_missing_reason": missing_reason,
            "selected": ref(folder / "selected.json"), "source": ref(source_file),
            "attempt_receipts": receipts, "candidates": candidates}


def totals(count, primary, failed):
    candidates = [c for t in failed.values() for c in t["candidates"].values()]
    recovered = Counter(c["secondary_label"] for c in candidates if c["secondary_label"] is not None)
    augmented = primary + recovered
    return {"primary_targets": count, "primary_complete_packets": count - len(failed), "primary_missing_packets": len(failed),
            "primary_labels_by_value": {k: primary[k] for k in VALUES}, "primary_valid_labels": primary.total(),
            "primary_missing_labels": 3 * count - primary.total(), "secondary_labels_by_value": {k: recovered[k] for k in VALUES},
            "augmented_labels_by_value": {k: augmented[k] for k in VALUES}, "labels_available_in_secondary": augmented.total(),
            "secondary_conflicts": sum(c["agreement"] == "conflicting" for c in candidates),
            "unresolved_in_secondary": 3 * count - augmented.total()}


def wave(study, protocol, count, frame, plan):
    base = ROOT / "runs" / study
    registration, ledger, writing = base / "registration.json", base / "relevance-complete.json", base / "write-complete.json"
    reg, records = read(registration), read(ledger)
    endpoint = read(base / "endpoints.json")["grader"]
    tasks = set(reg["inputs"])
    require(reg["id"] == study and reg.get("frame_id", reg["id"]) == frame["id"]
            and reg["code"][LABEL_MODULE] == file_hash(ROOT / LABEL_MODULE)
            and reg["protocol_sha256"] == file_hash(protocol)
            and reg["assigned"]["relevance"] == len(tasks) == len(records) == count
            and {r["task"] for r in records} == tasks, "Incomplete or changed prospective registration")
    writers = {r["task"]: r for r in read(writing) if r["stage"] == "write" and r["arm"] == "free"}
    require(writers.keys() == tasks, "Free-form writer schedule differs from the registered tasks")
    primary, failed = Counter(), {}
    for row in records:
        task = row["task"]
        require(row["stage"] == "relevance" and row["arm"] == "three", "Unexpected relevance allocation")
        folder = selected(base, row)
        labels = (row["result"] or {}).get("labels", {})
        if labels:
            require(set(labels) == set(pool_sources(plan, task)) and len(labels) == 3
                    and {r["alias"] for r in labels.values()} == set(_ALIASES)
                    and all(r["label"] in VALUES for r in labels.values()), "Invalid sealed whole-packet labels")
            primary.update(r["label"] for r in labels.values())
        else:
            failed[task] = failed_packet(base, row, folder, reg["inputs"][task], writers, frame, plan, endpoint)
    summary = {"registration": ref(registration), "primary_ledger": ref(ledger), "writer_ledger": ref(writing),
               "totals": totals(count, primary, failed)}
    return summary, tasks, primary, failed


def audit(*, original_only=False):
    extension_path = ROOT / "protocols/diagnostics" / f"{FULL}.json"
    extension = read(extension_path)
    frame = read_json(asset_bytes(ROOT, extension["parent_protocol"]))
    plan = read_json(asset_bytes(ROOT, frame["source_plan"]))
    previous = read_json(asset_bytes(ROOT, extension["parent_artifacts"]["partial-label-audit.json"]))
    checker = previous["frozen_scope"]["candidate_validator_module"]
    asset_bytes(ROOT, checker)
    require(frame["id"] == extension["frame_identity"] == STUDY and extension["id"] == FULL,
            "Incorrect frame identity for the two waves")
    studies = [(STUDY, ROOT / extension["parent_protocol"]["path"], frame["cohort"]["questions"])]
    if not original_only:
        studies.append((FULL, extension_path, extension["remaining_tasks"]))
    for study, _, _ in studies:
        require((ROOT / "runs" / study / "relevance-complete.json").is_file(),
                f"Waiting for the completed prospective relevance ledger for {study}")
    waves, tasks, primary, failed = {}, set(), Counter(), {}
    for study, protocol, count in studies:
        summary, batch, counts, partial = wave(study, protocol, count, frame, plan)
        require(not tasks.intersection(batch), "The two waves share a target")
        if study == STUDY:
            require(summary["registration"] == extension["parent_registration"]
                    and summary["primary_ledger"] == extension["parent_stage_seals"]["relevance"]
                    and summary["writer_ledger"] == extension["parent_stage_seals"]["write"]
                    and partial.keys() == previous["targets"].keys(), "The frozen first wave differs")
            for task, result in partial.items():
                for alias, case in result["candidates"].items():
                    old = previous["targets"][task]["candidates"][alias]
                    require((case["source"], case["secondary_label"]) == (old["source"], old["secondary_label"])
                            and [r.get("entry_sha256") for r in case["attempts"]] ==
                            [r.get("entry_sha256") for r in old["attempts"]], "First-wave alias or judgment changed")
        waves[study] = summary
        tasks.update(batch)
        primary.update(counts)
        failed.update(partial)
    if not original_only:
        require(len(tasks) == extension["combined_tasks"] and tasks == set(plan["benchmark"]["tasks"]),
                "Combined relevance inputs do not cover the original BFCL cohort")
    return {"format": "bfcl-five-form-partial-label-audit/v2", "study": STUDY if original_only else FULL,
            "status": "secondary_offline_diagnostic", "frame": extension["parent_protocol"], "extension": ref(extension_path),
            "candidate_validator": checker, "packet_validator": ref(ROOT / LABEL_MODULE),
            "scope": "All primary-missing packets in the sealed relevance ledgers. Replay uses pre-reader requests, responses, source pools and writer selections.",
            "rule": "Each unique submitted A/B/C entry uses the original quote validator. At least one valid attempt and agreement of all valid labels are required. Each witness retains its exact field, quote and reason. Semantic indeterminate is a validated label. A conflict or absence of valid attempts has a null secondary label.",
            "reader_outputs_accessed": False, "new_provider_calls": 0, "waves": waves,
            "totals": totals(len(tasks), primary, failed), "targets": failed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-original", action="store_true", help="Reproduce the sealed 45-question audit and print its counts.")
    args = parser.parse_args()
    try:
        result = audit(original_only=args.check_original)
    except ContractError as exc:
        parser.exit(1, f"{exc}\n")
    if not args.check_original:
        output = ROOT / "artifacts/studies" / FULL / "partial-label-audit.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        seal(output, result)
        print(output)
    print(canonical(result["totals"]).decode())


if __name__ == "__main__":
    main()
