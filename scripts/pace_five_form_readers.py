"""Continue the frozen six-arm consultations, adjusting concurrency to confirmed provider errors."""

import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
import fcntl
from multiprocessing import get_context
from pathlib import Path
from time import sleep, time

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import canonical, digest
from agent_memory_eval.contracts.validation import ROOT
from agent_memory_eval.experiments.batch_recovery import stage_lease
from agent_memory_eval.reproduction.freeze import implementation_identity
from agent_memory_eval.study import lookup_execution
from agent_memory_eval.study.adapters.tau_reader_operations import ReaderAdmission
from agent_memory_eval.study.lookup_episode import resolve_models
from agent_memory_eval.study.lookup_execution import ConcurrentExpenses, _run_task
from agent_memory_eval.study.records import fixed, read
from agent_memory_eval.study.five_form_episode import run_episode
from run_five_form_policy import STUDY, readers, registration


SIMULATOR_SPACING_SECONDS = 0.75


class PacedExpenses(ConcurrentExpenses):
    """Hold a simulator wire before dispatch while its shared provider is throttling."""

    def __init__(self, directory, reg, simulator):
        super().__init__(directory, reg["max_usd"])
        common = directory.parent.parent / "customer-simulator-admission"
        common.mkdir(exist_ok=True)
        control = reg["approval"]
        self.admission = ReaderAdmission(directory, control["retry_http"], control["retry_cooldown_seconds"])
        self.simulator_gate = ReaderAdmission(common, control["retry_http"], control["retry_cooldown_seconds"])
        self.dispatch_clock = common / "last-dispatch"
        self.simulator = simulator
        self.is_simulator = False

    def before(self, wire, model):
        self.is_simulator = model["id"] == self.simulator
        if self.is_simulator:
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
    minimum = initial if domain == "retail" else 1
    codes = {f"HTTP_{code}" for code in spec["retry_http"]}
    with stage_lease(directory):
        fixed(directory / "dispatch-policy.json", dict(registration_sha256=reg_hash, script_sha256=digest(Path(__file__).read_bytes()),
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
