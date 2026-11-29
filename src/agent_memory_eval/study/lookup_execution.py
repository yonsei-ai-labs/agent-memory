"""Process-safe accounting and execution of the registered optional transfer readers."""
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from contextlib import contextmanager
from decimal import Decimal
import fcntl
import multiprocessing
import os
from pathlib import Path

from agent_memory_eval.analysis.recorded_decisions import RecordedDecisions, require
from agent_memory_eval.contracts.core import canonical, digest, new_id, read_json
from agent_memory_eval.experiments.batch_recovery import _restore_result, stage_lease
from agent_memory_eval.experiments.forms_batch import endpoint_terms
from agent_memory_eval.memory.tools import memory_tools
from agent_memory_eval.models.expense_ledger import ExpenseLedger
from agent_memory_eval.models.openrouter import ProviderError
from agent_memory_eval.reproduction.freeze import implementation_identity
from agent_memory_eval.study.adapters.tau_reader_operations import ReaderAdmission
from agent_memory_eval.study.records import fixed, read


class ConcurrentExpenses:
    """One sequential wire per native process; serialize reservations across the domain."""
    def __init__(self, directory, cap):
        self.directory = directory
        self.deadline = float('inf')
        self.unknown_cost = False
        self.stage = 'lookup'
        self.run_id = None
        self.pending = None
        self.calls = 0
        path = directory / 'expenses.jsonl'
        with self.locked():
            self.ledger = ExpenseLedger(path, cap, 200000, self.deadline)
            self.offset = path.stat().st_size if path.exists() else 0

    @contextmanager
    def locked(self):
        with (self.directory / 'expenses.lock').open('ab') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def refresh(self):
        path = self.ledger.path
        if path.exists():
            with path.open('rb') as stream:
                stream.seek(self.offset)
                for line in stream:
                    require(line.endswith(b'\n'), 'Unreconciled request reservation')
                    self.ledger.apply(read_json(line))
                self.offset = stream.tell()

    def before(self, wire, model):
        if self.unknown_cost:
            raise ProviderError('UNPRICED_SLOT')
        with self.locked():
            self.refresh()
            self.ledger.stage, self.ledger.run_id = self.stage, self.run_id
            self.ledger.before(wire, model)
            self.pending = self.ledger.calls
            self.calls += 1
            self.offset = self.ledger.path.stat().st_size

    def after(self, response):
        with self.locked():
            self.refresh()
            require(self.pending in self.ledger.open, 'Response without a reserved request')
            usage = response.get('usage') or {}
            cost = usage.get('cost')
            if type(cost) in (int, float) and Decimal(str(cost)).is_finite() and cost >= 0:
                self.ledger.append(dict(seq=self.pending, cost=str(cost), generation=response.get('id')))
                self.offset = self.ledger.path.stat().st_size
            else:
                self.unknown_cost = True
            self.pending = None
        if getattr(self, 'admission', None):
            self.admission.response(response)


_CONTEXT = None


def _init_worker(workspace, directory, reg, models, judge, episode_fn=None):
    global _CONTEXT
    if episode_fn is None:
        from agent_memory_eval.study.lookup_episode import run_episode as episode_fn
    guard = ConcurrentExpenses(directory, reg['max_usd'])
    approval = reg['approval']
    guard.admission = ReaderAdmission(directory, approval['retry_http'], approval['retry_cooldown_seconds'])
    _CONTEXT = workspace, directory, reg, models, judge, guard, episode_fn


def _run_task(task):
    workspace, domain, reg, models, judge, guard, run_episode = _CONTEXT
    for arm in reg['arm_orders'][task]:
        slot = domain / task / arm
        slot.mkdir(parents=True, exist_ok=True)
        for number in range(1, reg['approval']['max_attempts_per_slot'] + 1):
            folder = slot / f'attempt-{number}'
            if folder.exists():
                if not (folder/'result.json').is_file():
                    assignment = read(slot / f'attempt-{number}.json')
                    restored = _restore_result(folder, assignment)
                    require(restored.get('log_sha256'), f'Open attempt needs reconciliation: {folder}')
                    fixed(folder/'result.json', restored)
                result = read(folder/'result.json')
                require(result['log_sha256'] == digest((folder/'log.jsonl').read_bytes()), 'Changed lookup journal')
            else:
                guard.admission.before_episode()
                try:
                    marker = slot / f'attempt-{number}.json'
                    assignment = dict(phase='solve', status='started', task_id=task, arm=arm, repetition=1,
                                      run_id=read(marker)['run_id'] if marker.exists() else new_id('r'))
                    fixed(marker, assignment)
                    folder.mkdir()
                    guard.run_id, guard.unknown_cost = assignment['run_id'], False
                    result = guard.admission.run(lambda _row, _writer: run_episode(
                        workspace, reg, task, arm, folder, guard, models=models, judge_model=judge,
                        run_id=guard.run_id), None, None)
                    require(result['log_sha256'] == digest((folder/'log.jsonl').read_bytes()), 'Bad native result seal')
                    fixed(folder/'result.json', result)
                finally:
                    guard.admission.close()
            code = result.get('error_code')
            require(code not in {'STUDY_LIMIT', 'BATCH_STUDY_LIMIT', 'OPENROUTER_API_KEY_MISSING', 'HTTP_401', 'HTTP_403', 'HTTP_402', 'ContractError', 'TASK_START_MISMATCH', 'FIRST_PASS_MISMATCH'},
                    f'Stopped lookup at {task}/{arm}: {code}')
            if result.get('official_success') is not None or code not in {f'HTTP_{n}' for n in reg['approval']['retry_http']}:
                break
    return task


def run_reader_tasks(workspace, directory, reg, models, judge, tasks, *, episode_fn=None):
    """Resume sealed slots in bounded native processes, with one expense ledger for the domain."""
    width = reg['max_concurrent_tasks']
    with ProcessPoolExecutor(max_workers=width, mp_context=multiprocessing.get_context('fork'), initializer=_init_worker,
                             initargs=(workspace, directory, reg, models, judge, episode_fn)) as pool:
        jobs = {pool.submit(_run_task, task) for task in tasks[:width]}
        remaining = iter(tasks[width:])
        while jobs:
            done, jobs = wait(jobs, return_when=FIRST_COMPLETED)
            for job in done:
                print(reg['benchmark'], 'complete', job.result(), flush=True)
            for _ in done:
                task = next(remaining, None)
                if task is not None:
                    jobs.add(pool.submit(_run_task, task))


def execute(workspace, root, bench, phase):
    from agent_memory_eval.study.lookup_catalog import prepare
    from agent_memory_eval.study.lookup_episode import resolve_models, run_episode
    reg = prepare(workspace, bench)
    ref = reg['registration_ref']
    require(digest((root/ref['path']).read_bytes()) == ref['sha256'], 'Protocol differs from frozen checkout')
    tasks = sorted(reg['tasks'], key=lambda t: digest(canonical([reg['id'], bench, t, 'order'])))
    first = tasks[0]
    if phase == 'preflight':
        checks = [run_episode(workspace, reg, first, arm, None, None, dry_run=True) for arm in reg['arm_orders'][first]]
        print(bench, 'tasks', len(tasks), 'smoke task', first, 'preflight', [(x['arm'], x['http_calls'], x['first_worker_request_sha256']) for x in checks], flush=True)
        return
    require(bool(os.environ.get('OPENROUTER_API_KEY')), 'Missing OpenRouter credentials')
    directory = workspace/'runs'/reg['id']/bench
    directory.mkdir(parents=True, exist_ok=True)
    with stage_lease(directory):
        approval = read(root/'artifacts'/'approvals'/f"{reg['id']}.json")
        caps = approval['domain_maximum_usd']
        require(approval['study_id'] == reg['id'] and approval['protocol_sha256'] == ref['sha256']
                and caps[bench] == reg['max_usd']
                and sum(Decimal(v) for v in caps.values()) <= Decimal(approval['maximum_usd']),
                'Lookup registration exceeds the authorization')
        reg['approval'] = approval
        reg['implementation'] = implementation_identity(root)
        models, judge = resolve_models(workspace, reg)
        reg['endpoint_terms'] = endpoint_terms(dict(models, **({'grader':judge} if judge else {})))
        fixed(directory/'registration.json', reg)
        if phase == 'run':
            require((directory/'smoke.json').is_file() and read(directory/'smoke.json')['registration_sha256'] == digest(canonical(reg)),
                    'Verified smoke receipt is required')
        run_reader_tasks(workspace, directory, reg, models, judge, [first] if phase == 'smoke' else tasks)
        if phase == 'smoke':
            logs, sessions = {}, set()
            for arm in reg['arm_orders'][first]:
                result_path = max((directory/first/arm).glob('attempt-*/result.json'))
                row = read(result_path)
                require(type(row.get('official_success')) is bool, 'Inspect ungraded smoke before proceeding')
                journal = RecordedDecisions(result_path.parent, row['run_id'], row['log_sha256'])
                wire = journal.blobs.get(next(q['request_ref'] for q in journal.requests if q['actor_role'] == 'worker'))
                tools = memory_tools(['memory_list', 'memory_get'], page_size=reg['max_page_size'], read_descriptions=reg['arms'][arm])
                require(wire['tools'][-2:] == tools, 'Wrong first-wire tool schema or wording')
                wire['tools'] = wire['tools'][:-2]
                require(digest(canonical(wire)) == reg['sources'][first]['first_worker_request_sha256'],
                        'First public wire changed outside the assigned lookup tools')
                expected_items = [item for donor in reg['candidates'][first] for item in reg['banks'][donor]['items']]
                require(journal.items == expected_items, 'Smoke session does not have the registered ordered lessons')
                sessions.add(row['session_id'])
                logs[arm] = row['log_sha256']
            require(len(sessions) == 3, 'Smoke reused a native session')
            fixed(directory/'smoke.json', dict(task=first, registration_sha256=digest(canonical(reg)), logs=logs))
