"""Run or replay the prospectively registered 45-question BFCL memory policy study."""

import argparse
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import ContractError, canonical, digest, read_json
from agent_memory_eval.experiments.batch_recovery import stage_lease
from agent_memory_eval.experiments.forms_batch import endpoint_terms
from agent_memory_eval.models import ProviderError
from agent_memory_eval.models.openrouter import OpenRouterClient
from agent_memory_eval.recording.assets import asset_bytes, publish_json
from agent_memory_eval.runner.bfcl_relevance import load_inputs
from agent_memory_eval.study.adapters.bfcl_transfer import hosted_model
from agent_memory_eval.study.adapters.tau_banking import judge_endpoint
from agent_memory_eval.study.lookup_execution import ConcurrentExpenses
from agent_memory_eval.study.records import read

ROOT = Path(__file__).resolve().parents[1]
STUDY = "bfcl-five-forms-45-01"
CODE = [
    "scripts/run_bfcl_five_forms.py",
    *[f"src/agent_memory_eval/study/bfcl_five_{part}.py" for part in ("writers", "labels", "reader")],
]
FATAL = {
    "HTTP_401",
    "HTTP_402",
    "HTTP_403",
    "STUDY_LIMIT",
    "MODEL_IDENTITY_MISMATCH",
    "UNPINNED_ROUTE",
    "OPENROUTER_API_KEY_MISSING",
    "CREDENTIAL_IN_RESPONSE",
}


class Admission:
    def __init__(self):
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.resume_at = 0.0

    def before(self):
        while not self.stop.is_set():
            with self.lock:
                remaining = self.resume_at - time.monotonic()
            if remaining <= 0:
                return
            self.stop.wait(remaining)
        raise RuntimeError("Stage stopped before sending another request")

    def backoff(self, seconds):
        with self.lock:
            self.resume_at = max(self.resume_at, time.monotonic() + seconds)


def seal(path, result):
    if path.exists():
        require(read(path) == result, "Frozen file differs: " + str(path))
    else:
        publish_json(path, result)


def file_hash(path):
    return digest(path.read_bytes())


def shared_source_hash():
    return digest(
        canonical(
            {
                str(p.relative_to(ROOT)): file_hash(p)
                for p in sorted((ROOT / "src/agent_memory_eval").rglob("*.py"))
                if str(p.relative_to(ROOT)) not in CODE
            }
        )
    )


def verify_receipt(folder, receipt):
    for i, entry in enumerate(receipt["wires"], 1):
        request = folder / f"request-{i}.json"
        response = folder / f"response-{i}.json"
        require(
            file_hash(request) == entry["request"]
            and file_hash(response) == entry["response"]
            and digest(canonical(read(request))) == entry["wire_sha256"],
            "Stored wire or response changed",
        )
    if receipt["status"] == "error":
        files = sorted(
            [
                *folder.glob("request-*.json"),
                *folder.glob("response-*.json"),
                *folder.glob("error-response-*.json"),
            ]
        )
        require(
            receipt["partial_files"] == {p.name: file_hash(p) for p in files},
            "Incomplete wire evidence changed",
        )


def configuration():
    path = ROOT / "protocols/diagnostics" / (STUDY + ".json")
    permission = read(ROOT / "artifacts/approvals" / (STUDY + ".json"))
    protocol = read_json(asset_bytes(ROOT, permission["protocol"]))
    require(
        path == ROOT / permission["protocol"]["path"]
        and protocol["id"] == permission["id"] == STUDY
        and protocol["max_usd"] == permission["max_usd"]
        and permission["covered_stages"] == protocol["stages"],
        "Approval does not match this study",
    )
    for k in (
        "reference_frame",
        "source_plan",
        "source_registration",
        "roster",
        "forms_plan",
        "first_pass_release",
        "model_profile",
    ):
        asset_bytes(ROOT, protocol[k])
    return protocol


def endpoints(protocol):
    profile = read_json(asset_bytes(ROOT, protocol["model_profile"]))
    conn = read_json(asset_bytes(ROOT, profile["connection"]))
    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(hosted_model, conn["worker"])
        judge = pool.submit(judge_endpoint, profile)
        models = {"worker": worker.result(), "grader": judge.result()}
    require(
        endpoint_terms(models) == {r: profile["endpoint_terms"][r] for r in models}
        and all(m["canonical_slug"] == profile["expected_revisions"][r] for r, m in models.items()),
        "Pinned model identity, route or billing terms differ",
    )
    return models


class RecordedCall:
    def __init__(self, parent, folder, stage, name, attempt, feedback, model, protocol, admission):
        self.folder, self.attempt, self.validation_feedback = folder, attempt, feedback
        self.entries = []
        self.guard = ConcurrentExpenses(parent, protocol["max_usd"])
        self.guard.stage = stage
        self.guard.run_id = f"{stage}/{name}/attempt-{attempt}"
        route = {
            "only": [model["selected_endpoint"]["tag"]],
            "allow_fallbacks": False,
            "require_parameters": True,
        }
        self.client = OpenRouterClient(
            model, self.guard, route=route, max_input_bytes=256000, timeout_seconds=90
        )
        self.model = model
        self.admission = admission
        self.backoffs = protocol["retries"]["cooldown_seconds"]

    def __call__(self, wire):
        i = len(self.entries) + 1
        request = self.folder / f"request-{i}.json"
        response = self.folder / f"response-{i}.json"
        if request.exists() and not response.exists():
            raise ProviderError("INTERRUPTED_WIRE", submitted=None)
        seal(request, wire)
        if response.exists():
            result = read(response)
        else:
            self.admission.before()
            try:
                result = self.client.respond(wire)
            except ProviderError as error:
                if error.code in FATAL:
                    self.admission.stop.set()
                if error.code in {"HTTP_429", "HTTP_503"}:
                    self.admission.backoff(self.backoffs[min(self.attempt, len(self.backoffs)) - 1])
                if error.response is not None:
                    seal(self.folder / f"error-response-{i}.json", error.response)
                raise
            seal(response, result)
        self.entries.append(
            {
                "request": file_hash(request),
                "response": file_hash(response),
                "wire_sha256": digest(canonical(wire)),
                "generation": result.get("id"),
            }
        )
        if (
            result.get("model") not in (self.model["id"], self.model["canonical_slug"])
            or result.get("provider") != self.model["selected_endpoint"]["provider_name"]
        ):
            self.admission.stop.set()
            raise ProviderError("MODEL_IDENTITY_MISMATCH")
        return result


def slot(parent, stage, task, arm, operation, model, protocol, admission):
    name = task + "/" + arm
    folder = parent / stage / task / arm
    folder.mkdir(parents=True, exist_ok=True)
    retries = protocol["retries"]
    transient = {"HTTP_" + str(n) for n in retries["transient_http"]}
    transient.update(
        {
            "TRANSPORT_UNKNOWN",
            "PROVIDER_RESPONSE_ERROR",
            "INTERRUPTED_WIRE",
            "INVALID_RESPONSE_JSON",
            "INVALID_RESPONSE_SHAPE",
        }
    )
    feedback = ""
    for attempt in range(1, retries["attempts"] + 1):
        local = folder / f"attempt-{attempt}"
        local.mkdir(exist_ok=True)
        result_file = local / "result.json"
        if result_file.exists():
            receipt = read(result_file)
            verify_receipt(local, receipt)
        else:
            call = RecordedCall(parent, local, stage, name, attempt, feedback, model, protocol, admission)
            try:
                value = operation(call)
            except ContractError as error:
                code = error.code if isinstance(error, ProviderError) else str(error)
                if code in FATAL:
                    admission.stop.set()
                    raise
                retryable = code in transient or (
                    stage in {"write", "relevance"} and not isinstance(error, ProviderError)
                )
                if not retryable and not isinstance(error, ProviderError):
                    admission.stop.set()
                    raise
                files = sorted(
                    [
                        *local.glob("request-*.json"),
                        *local.glob("response-*.json"),
                        *local.glob("error-response-*.json"),
                    ]
                )
                receipt = {
                    "status": "error",
                    "error": code[:750],
                    "retryable": retryable,
                    "wires": call.entries,
                    "partial_files": {p.name: file_hash(p) for p in files},
                }
            else:
                receipt = {"status": "completed", "value": value, "wires": call.entries}
            seal(result_file, receipt)
        if receipt["status"] == "completed" or not receipt["retryable"] or attempt == retries["attempts"]:
            chosen = {
                "stage": stage,
                "task": task,
                "arm": arm,
                "attempt": attempt,
                "attempt_sha256": file_hash(result_file),
                "result": receipt.get("value"),
                "error": receipt.get("error"),
            }
            seal(folder / "selected.json", chosen)
            return chosen
        feedback = receipt["error"]
        if feedback in transient:
            admission.stop.wait(retries["cooldown_seconds"][attempt - 1])


def collect(parent, stage, jobs, model, protocol):
    tasks = {}
    admission = Admission()
    with ThreadPoolExecutor(max_workers=protocol["concurrency"][stage]) as pool:
        for t, a, op in jobs:
            tasks[pool.submit(slot, parent, stage, t, a, op, model, protocol, admission)] = (t, a)
        rows = []
        try:
            for future in as_completed(tasks):
                rows.append(future.result())
                if len(rows) % 25 == 0 or len(rows) == len(tasks):
                    print(f"{stage} {len(rows)}/{len(tasks)}", flush=True)
        except BaseException:
            admission.stop.set()
            for pending in tasks:
                pending.cancel()
            raise
    rows.sort(key=lambda r: (r["task"], r["arm"]))
    seal(parent / (stage + "-complete.json"), rows)
    return rows


def ordered(policy, tasks, arms):
    ordered_tasks = sorted(tasks, key=lambda t: digest(canonical([STUDY, policy, t])))
    for shift in range(len(arms)):
        for i, t in enumerate(ordered_tasks):
            yield t, arms[(i + shift) % len(arms)]


def main():
    from agent_memory_eval.study.bfcl_five_labels import label_one
    from agent_memory_eval.study.bfcl_five_reader import read_one
    from agent_memory_eval.study.bfcl_five_writers import prepare, write_one

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--through", choices=["prepare", "write", "relevance", "read"], default="read")
    args = parser.parse_args()
    spec = configuration()
    destination = ROOT / "runs" / STUDY
    with stage_lease(destination):
        data = prepare(ROOT, spec)
        code = {p: file_hash(ROOT / p) for p in CODE}
        reg = {
            "id": STUDY,
            "code": code,
            "shared_source_sha256": shared_source_hash(),
            "protocol_sha256": file_hash(ROOT / "protocols/diagnostics" / (STUDY + ".json")),
            "assigned": {"write": 225, "relevance": 45, "read": 270},
            "inputs": {t: digest(canonical(row)) for t, row in sorted(data.items())},
        }
        require(len(data) == 45, "Incorrect source count")
        seal(destination / "registration.json", reg)
        for t, row in data.items():
            folder = destination / "sources"
            folder.mkdir(exist_ok=True)
            seal(folder / (t + ".json"), row)
        print("Verified 45 sealed source inputs and original candidate pools", flush=True)
        if args.through == "prepare":
            return
        models = endpoints(spec)
        seal(
            destination / "endpoints.json",
            {
                k: {"id": m["id"], "revision": m["canonical_slug"], "terms": endpoint_terms({k: m})[k]}
                for k, m in models.items()
            },
        )
        writer_jobs = [
            (t, a, lambda call, t=t, a=a: write_one(data[t], a, spec, call))
            for t, a in ordered("write", data, spec["forms"])
        ]
        writes = collect(destination, "write", writer_jobs, models["worker"], spec)
        if args.through == "write":
            return
        memories = {t: {} for t in data}
        for row in writes:
            if row["result"] is not None:
                memories[row["task"]][row["arm"]] = row["result"]

        def has_pool(t):
            return all("free" in memories[s] for s in data[t]["pool"])

        def judge(t, call):
            if not has_pool(t):
                return {"task": t, "labels": {}, "missing_reason": "candidate_writer_unavailable"}
            return label_one(data[t], memories, spec, call)

        labels = collect(
            destination,
            "relevance",
            [(t, "three", lambda c, t=t: judge(t, c)) for t in sorted(data)],
            models["grader"],
            spec,
        )
        require(len(labels) == 45, "Prospective candidate labels must be frozen before readers")
        if args.through == "relevance":
            return
        plan = read_json(asset_bytes(ROOT, spec["source_plan"]))
        setup = read_json(asset_bytes(ROOT, plan["benchmark"]["setup"]))
        cases = {
            cat: [t for t, d in data.items() if d["category"] == cat]
            for cat in ("irrelevance", "live_relevance")
        }
        _, is_empty = load_inputs(
            ROOT / ".local/benchmark-portability/bfcl-6ea5797", dict(setup, tasks=cases)
        )

        def reader(t, arm, call):
            if (arm == "select" and not has_pool(t)) or (arm != "select" and arm not in memories[t]):
                return {
                    "task": t,
                    "arm": arm,
                    "source_success": data[t]["source_success"],
                    "success": None,
                    "termination_reason": "candidate_writer_unavailable",
                }
            return read_one(data[t], arm, memories, spec, call, is_empty)

        jobs = [(t, a, lambda c, t=t, a=a: reader(t, a, c)) for t, a in ordered("read", data, spec["arms"])]
        collect(destination, "read", jobs, models["worker"], spec)


if __name__ == "__main__":
    main()
