"""Register and execute the approved new-customer memory selection diagnostic."""
import argparse
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from itertools import permutations
import multiprocessing
import os
from pathlib import Path
import time

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import canonical, digest
from agent_memory_eval.contracts.validation import ROOT
from agent_memory_eval.experiments.batch_recovery import stage_lease
from agent_memory_eval.models import ProviderError
from agent_memory_eval.study.adapters.tau_reader_operations import ReaderAdmission
from agent_memory_eval.study.records import fixed, read
from agent_memory_eval.study.selection_execution import RecordedCall, resolve, transient, wire_audit


PROTOCOL = Path("protocols/diagnostics/new-customer-memory-selection-01.json")
STUDY = ROOT / "runs/new-customer-memory-selection-01"
ARMS = ("none", "recent", "select")
DELAYS = (120, 600)
LIVE = {}


def blocks(manifest):
    orders = list(permutations(ARMS))
    result = []
    for domain, part in manifest["benchmarks"].items():
        for repeat in (1, 2):
            for index, case in enumerate(part["evaluation_only"]):
                order = orders[(index + 3 * (repeat - 1)) % len(orders)]
                result.append(dict(domain=domain, task=case["object_id"], index=index, repeat=repeat,
                                   arms=list(order), seed=20261129 + repeat - 1,
                                   smoke=(index == 0 and repeat == 1)))
    return result


def admission():
    return ReaderAdmission(STUDY, [429, *range(500, 600)], DELAYS)


def execute_arm(block, arm):
    from agent_memory_eval.study.selection_episode import run_episode
    from agent_memory_eval.study.selection_grade import GradeUnavailable, grade
    domain = block["domain"]
    case = LIVE["manifest"]["benchmarks"][domain]["evaluation_only"][block["index"]]
    banks = LIVE["banks"][domain]
    folder = STUDY / domain / block["task"] / str(block["repeat"]) / arm
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "result.json").exists():
        return read(folder / "result.json")
    with stage_lease(folder):
        for attempt in (1, 2, 3):
            directory = folder / f"attempt-{attempt}"
            directory.mkdir(exist_ok=True)
            verdict = directory / "error.json"
            if verdict.exists():
                code = read(verdict)["code"]
                if not transient(code) or attempt == 3:
                    break
                time.sleep(max(0, read(verdict)["at"] + DELAYS[attempt - 1] - time.time()))
                continue
            gate = admission()
            gate.before_episode()
            call = RecordedCall(STUDY, directory, LIVE["models"], LIVE["settings"], banks, block["seed"], gate)
            def work(_unused, _writer):
                # A restart replays recorded responses against a pristine DB, matching each exact wire.
                episode = run_episode(domain, case, arm, block["repeat"], block["seed"], banks, LIVE["rule"], call)
                fixed(directory / "episode.json", episode)
                try:
                    score = grade(domain, case, episode, call)
                except GradeUnavailable:
                    score = dict(correct=None, reason="blind_grade_unavailable")
                fixed(directory / "grade.json", score)
                evidence = wire_audit(directory, banks, case, arm, episode)
                fixed(directory / "wire-audit.json", evidence)
                return dict(domain=domain, task=block["task"], repeat=block["repeat"], arm=arm,
                            status="graded" if score["correct"] is not None else "missing",
                            reason=score.get("reason"), attempt=attempt, correct=score["correct"],
                            episode_sha256=digest(canonical(episode)), grade_sha256=digest(canonical(score)),
                            wire_audit_sha256=digest(canonical(evidence)))
            try:
                result = gate.run(work, None, None)
            except ProviderError as error:
                code = error.code
                if not transient(code):
                    raise
                if code == "TRANSPORT_UNKNOWN":
                    gate.response({"error": {"code": 503}})
                fixed(verdict, dict(code=code, at=time.time()))
                if attempt < 3:
                    time.sleep(DELAYS[attempt - 1])
                continue
            finally:
                gate.close()
            fixed(folder / "result.json", result)
            return result
        result = dict(domain=domain, task=block["task"], repeat=block["repeat"], arm=arm,
                      status="missing", correct=None, attempt=attempt, reason=code)
        fixed(folder / "result.json", result)
        return result


def run_block(block):
    rows = [execute_arm(block, arm) for arm in block["arms"]]
    print(block["domain"], block["task"], block["repeat"], [r["status"] for r in rows], flush=True)
    return rows


def registration(manifest):
    import subprocess
    from agent_memory_eval.study.selection_sources import prepare
    from agent_memory_eval.study.selection_grade import grade_preflight
    from agent_memory_eval.adapters.tau2 import native_modules, verify_checkout
    native_modules(verify_checkout(ROOT / "data/tau2-bench"))
    dev, banks = prepare(ROOT, manifest)
    for domain, part in manifest["benchmarks"].items():
        base = ROOT / "data/tau2-bench/data/tau2/domains" / domain
        for filename, key in [("db.json", "db_sha256"), ("policy.md", "policy_sha256")]:
            require(digest((base / filename).read_bytes()) == part[key], "Changed native inputs")
    checks = grade_preflight()
    require(checks and all(checks.values()), "Failed blinded grading preflight")
    models, settings = resolve(ROOT)
    paths = ["src", "scripts/run_customer_selection.py", str(PROTOCOL), "uv.lock", "protocols/models/project-standard-v1.json"]
    tree = subprocess.check_output(["git", "ls-files", "-s", "--", *paths], cwd=ROOT)
    require(not subprocess.check_output(["git", "status", "--porcelain", "--", *paths], cwd=ROOT),
            "Uncommitted study implementation")
    slots = blocks(manifest)
    require(len(slots) == 24 and len({(b["domain"], b["task"], b["repeat"]) for b in slots}) == 24
            and sum(b["smoke"] for b in slots) == 2, "Invalid registered allocation")
    registry = dict(protocol_sha256=digest((ROOT / PROTOCOL).read_bytes()), implementation_tree=digest(tree),
                    proposal_inputs_sha256=digest(canonical(dev)), banks_sha256=digest(canonical(banks)),
                    profile=read(ROOT / "protocols/models/project-standard-v1.json")["expected_revisions"],
                    slots=slots, approved_max_usd="3.00", technical_retry_seconds=list(DELAYS),
                    grade_preflight=checks, user_authorization="2026-11-29 approval for 72 consultations including proposal, selection and retries up to USD 3.")
    fixed(STUDY / "registration.json", registry)
    LIVE.update(manifest=manifest, models=models, settings=settings, banks=banks)
    return dev, slots


def proposal(dev):
    from agent_memory_eval.study.selection_sources import propose
    folder = STUDY / "proposal"
    folder.mkdir(exist_ok=True)
    banks = [i for values in LIVE["banks"].values() for i in values]
    path = folder / "policy.json"
    if not path.exists():
        gate = admission()
        for number in (1, 2, 3):
            attempt = folder / f"attempt-{number}"
            attempt.mkdir(exist_ok=True)
            gate.before_episode()
            call = RecordedCall(STUDY, attempt, LIVE["models"], LIVE["settings"], banks, 20261129, gate)
            try:
                policy = gate.run(lambda *_: propose(dev, call), None, None)
            except ProviderError as error:
                if not transient(error.code) or number == 3:
                    raise
                time.sleep(DELAYS[number - 1])
            else:
                fixed(path, policy)
                break
    policy = read(path)
    fixed(folder / "seal.json", dict(policy_sha256=digest(canonical(policy)), dev_sha256=digest(canonical(dev))))
    return policy["rule"]


def smoke_gate(all_blocks):
    smoke = [b for b in all_blocks if b["smoke"]]
    comparisons = []
    graded = 0
    for block in smoke:
        hashes = set()
        for arm in block["arms"]:
            folder = STUDY / block["domain"] / block["task"] / str(block["repeat"]) / arm
            result = read(folder / "result.json")
            require(result.get("wire_audit_sha256"), "Smoke needs six attributable consultations")
            graded += result["status"] == "graded"
            base = folder / f"attempt-{result['attempt']}"
            audit = read(base / "wire-audit.json")
            require(digest(canonical(audit)) == result["wire_audit_sha256"], "Changed smoke audit")
            hashes.add(audit["first_worker_sha256"])
        require(len(hashes) == 1, "Worker first inputs differ between conditions")
        comparisons.append(dict(domain=block["domain"], task=block["task"], first_wire=hashes.pop()))
    fixed(STUDY / "smoke-gate.json", dict(completed=6, graded=graded, paired_first_inputs=comparisons))


def main(phase):
    STUDY.mkdir(parents=True, exist_ok=True)
    manifest = read(ROOT / PROTOCOL)
    os.environ["TAU2_DATA_DIR"] = str(ROOT / "data/tau2-bench/data")
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    with stage_lease(STUDY):
        dev, all_blocks = registration(manifest)
        print("Registered 72 consultations and USD 3.00 including all roles", flush=True)
        if phase == "preflight":
            return
        LIVE["rule"] = proposal(dev)
        if phase == "proposal":
            return
        if phase == "run":
            smoke_gate(all_blocks)
        selected = [b for b in all_blocks if b["smoke"] == (phase == "smoke")]
        workers = min(4, len(selected))
        todo = iter(selected)
        with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("fork")) as pool:
            pending = {pool.submit(run_block, next(todo)) for _ in range(workers)}
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
                for _ in done:
                    block = next(todo, None)
                    if block is not None:
                        pending.add(pool.submit(run_block, block))
        if phase == "smoke":
            smoke_gate(all_blocks)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["preflight", "proposal", "smoke", "run"])
    main(parser.parse_args().phase)
