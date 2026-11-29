"""Continue the frozen six-arm consultations, adjusting concurrency to confirmed provider errors."""

import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from datetime import datetime
import fcntl
from multiprocessing import get_context
from pathlib import Path
from time import sleep, time

from agent_memory_eval.analysis.recorded_decisions import RecordedDecisions, require
from agent_memory_eval.contracts.core import canonical, digest
from agent_memory_eval.contracts.validation import ROOT
from agent_memory_eval.experiments.batch_recovery import stage_lease
from agent_memory_eval.experiments.forms_supplement import cooldown_seconds
from agent_memory_eval.reproduction.freeze import implementation_identity
from agent_memory_eval.study import lookup_execution
from agent_memory_eval.study.adapters.tau_reader_operations import ReaderAdmission
from agent_memory_eval.study.lookup_episode import resolve_models
from agent_memory_eval.study.lookup_execution import ConcurrentExpenses, _run_task
from agent_memory_eval.study.records import fixed, read
from agent_memory_eval.study.five_form_episode import run_episode
from run_five_form_policy import STUDY, readers, registration


SIMULATOR_SPACING_SECONDS = 0.75


class DomainAdmission(ReaderAdmission):
    """The worker and native grader use a domain gate. Simulator replies use their shared wire gate."""

    def __init__(self, path, controls, expenses):
        path.mkdir(exist_ok=True)
        super().__init__(path, controls["retry_http"], controls["retry_cooldown_seconds"])
        self.expenses = expenses

    def response(self, data):
        if not self.expenses.is_simulator:
            super().response(data)


class PacedExpenses(ConcurrentExpenses):
    """Hold a simulator wire before dispatch while its shared provider is throttling."""

    def __init__(self, directory, reg, simulator):
        super().__init__(directory, reg["max_usd"])
        common = directory.parent.parent / "customer-simulator-admission"
        common.mkdir(exist_ok=True)
        control = reg["approval"]
        self.admission = DomainAdmission(directory / "worker-grader-admission", control, self)
        self.simulator_gate = ReaderAdmission(common, control["retry_http"], control["retry_cooldown_seconds"])
        self.dispatch_clock = common / "last-dispatch"
        self.simulator = simulator
        self.is_simulator = False
        self.retry_simulator_after = 0

    def before(self, wire, model):
        self.is_simulator = model["id"] == self.simulator
        if self.is_simulator:
            delay = self.retry_simulator_after - time()
            if delay > 0:
                sleep(delay)
            self.retry_simulator_after = 0
            self.simulator_gate.before_episode()
            with self.dispatch_clock.open("a+") as clock:
                fcntl.flock(clock, fcntl.LOCK_EX)
                clock.seek(0)
                last = float(clock.read() or 0)
                delay = min(SIMULATOR_SPACING_SECONDS, last + SIMULATOR_SPACING_SECONDS - time())
                if delay > 0:
                    sleep(delay)
                clock.seek(0)
                clock.truncate()
                clock.write(str(time()))
        super().before(wire, model)

    def after(self, response):
        if not self.is_simulator:
            return super().after(response)
        def record(*_):
            self.simulator_gate.response(response)
            return super(PacedExpenses, self).after(response)
        return self.simulator_gate.run(record, None, None)


def paced_episode(workspace, reg, task, arm, directory, guard, **kwargs):
    # Keep the individual slot's registered wait while other tasks can continue after
    # the *same* upstream simulator provides a successful recovery probe.
    guard.retry_simulator_after = 0
    number = int(directory.name.split("-")[1])
    if number in (2, 3):
        prev = directory.parent / f"attempt-{number - 1}"
        row = read(prev / "result.json")
        journal = RecordedDecisions(prev, row["run_id"], row["log_sha256"])
        end = journal.of_type("model.request_finished")[-1]
        finish = end["payload"]
        start = journal.starts[finish["request_id"]][0]["payload"]
        if start["actor_role"] == "user_simulator" and finish.get("response_ref"):
            error = journal.blobs.get(finish["response_ref"]).get("error") or {}
            require(row["error_code"] == f"HTTP_{error.get('code')}", "Retry requires the confirmed simulator receipt")
            received = datetime.fromisoformat(end["timestamp_utc"])
            minimum = reg["approval"]["retry_cooldown_seconds"][number - 2]
            guard.retry_simulator_after = received.timestamp() + cooldown_seconds(error, minimum, received)
    try:
        return run_episode(workspace, reg, task, arm, directory, guard, **kwargs)
    finally:
        guard.simulator_gate.close()


def init_worker(workspace, directory, reg, models, judge):
    guard = PacedExpenses(directory, reg, models["user_simulator"]["id"])
    lookup_execution._CONTEXT = workspace, directory, reg, models, judge, guard, paced_episode


def dispatch(workspace, domain):
    directory = workspace / "runs" / STUDY / domain / "readers"
    spec = registration(ROOT, workspace)
    part = spec["benchmarks"][domain]
    reg = read(directory / "registration.json")
    reg_hash = digest(canonical(reg))
    require(reg["id"] == STUDY and reg["benchmark"] == domain and reg["implementation"] == implementation_identity(ROOT)
            and reg["max_usd"] == part["reader_max_usd"] and reg["max_concurrent_tasks"] == part["reader_concurrency"]
            and read(directory / "smoke.json")["registration_sha256"] == reg_hash,
            "Continue the verified smoke with the frozen consultation implementation and budget")
    for ref in reg["relevance_seals"].values():
        require(digest((workspace / ref["path"]).read_bytes()) == ref["sha256"], "Changed candidate judgments")
    ordered = sorted(reg["tasks"], key=lambda t: digest(canonical([STUDY, domain, "order", t])))
    require(ordered and len(ordered) == part["count"], "Unexpected registered task population")
    maximum = part["reader_concurrency"]
    initial = {"retail": 3, "airline": 2}[domain]
    # Retail consultations are long. Three can retain their places during the shared
    # simulator cooldown while the wire gate still admits a single recovery probe.
    minimum = initial
    codes = {f"HTTP_{code}" for code in spec["retry_http"]}
    with stage_lease(directory):
        handover = directory / "role-gate-handover.json"
        receipt = read(handover)
        require(receipt["benchmark"] == domain and receipt["native_attempts_in_flight"] == 0
                and receipt["prior_dispatch_policy_sha256"] == digest((directory / "dispatch-policy.json").read_bytes())
                and receipt["registration_file_sha256"] == digest((directory / "registration.json").read_bytes()),
                "Handover must preserve the previous scheduler and frozen reader registration")
        with (directory / "expenses.jsonl").open("rb") as ledger:
            require(digest(ledger.read(receipt["expense_ledger_bytes"])) == receipt["expense_ledger_sha256"],
                    "Existing expenses differ from the idle handover")
        fixed(directory / "dispatch-role-gate.json", dict(registration_sha256=reg_hash, script_sha256=digest(Path(__file__).read_bytes()),
              handover_sha256=digest(handover.read_bytes()), simulator_gate_scope="once per upstream provider",
              initial=initial, minimum=minimum, maximum=maximum, consecutive_clean_tasks_for_increase=2,
              transient_attempts_on_task_for_decrease=2, retry_codes=sorted(codes), shared_simulator_cooldown=True,
              simulator_spacing_seconds=SIMULATOR_SPACING_SECONDS, scope="scheduling_only"))
        # Native attempts, conditions, HTTP wires, accounting and per-slot retries are those of the frozen reader.
        models, judge = resolve_models(workspace, reg)
        active_limit, clean = initial, 0
        capacity = directory / "dispatch-progress"
        capacity.mkdir(exist_ok=True)
        tasks = iter(t for t in ordered[1:] if not (capacity / (t + ".json")).exists())
        with ProcessPoolExecutor(max_workers=maximum, mp_context=get_context("fork"), initializer=init_worker,
                                 initargs=(workspace, directory, reg, models, judge)) as pool:
            pending = {}
            while True:
                while len(pending) < active_limit:
                    task = next(tasks, None)
                    if task is None:
                        break
                    pending[pool.submit(_run_task, task)] = task
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for job in done:
                    task = pending.pop(job)
                    require(job.result() == task, "Different returned reader task")
                    results = [read(f) for f in (directory / task).glob("*/attempt-*/result.json")]
                    require({r["arm"] for r in results} == set(reg["arm_orders"][task]), "Incomplete reader task")
                    transient = Counter(r["error_code"] for r in results if r.get("error_code") in codes)
                    errors = sum(transient.values())
                    clean = clean + 1 if not errors else 0
                    if errors >= 2:
                        active_limit = max(minimum, active_limit - 1)
                    elif clean >= 2:
                        active_limit = min(maximum, active_limit + 1)
                        clean = 0
                    fixed(capacity / (task + ".json"), dict(task=task, transient=dict(transient), limit_after=active_limit))
                    print(domain, "sealed", task, "provider retries", errors, "concurrency", active_limit, flush=True)
    # Let the original controller verify all 6N native journals and write its standard completion receipt.
    return readers(workspace, reg, spec, "read")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("benchmark", choices=("retail", "airline"))
    parser.add_argument("--workspace", type=Path, required=True)
    args = parser.parse_args()
    print(dispatch(args.workspace.resolve(), args.benchmark), flush=True)
