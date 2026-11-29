"""Audit A/B/C native results and their sealed, optional cross-task memory exposures."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal
import json
from pathlib import Path

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import canonical, digest, read_json
from agent_memory_eval.models.expense_ledger import read_run_reservations
from agent_memory_eval.study.lookup_analysis import ARMS, BINARY, EFFORT, domain_summary, episode
from agent_memory_eval.study.records import fixed


REG = ANNOTATIONS = EXPENSES = None


def _worker(reg, annotations, expenses):
    global REG, ANNOTATIONS, EXPENSES
    REG, ANNOTATIONS, EXPENSES = reg, annotations, expenses


def _snapshot(domain, task, arm):
    slot = domain / task / arm
    paths = {p.with_suffix('') for p in slot.glob('attempt-*') if p.is_dir() or p.suffix == '.json'}
    folders = sorted(paths, key=lambda p: int(p.name.removeprefix('attempt-')))
    return domain, task, arm, [(p, (p/'result.json').is_file()) for p in folders]


def allocation(args):
    domain, task, arm, folders = args
    attempts, packets = [], []
    for number, (folder, sealed) in enumerate(folders, 1):
        require(folder.name == f'attempt-{number}', 'Unexpected gap in attempt sequence')
        marker = read_json(folder.with_suffix('.json').read_bytes())
        require((marker['task_id'], marker['arm']) == (task, arm), 'Misplaced attempt assignment')
        if not sealed:
            require(number == len(folders), 'Unsealed attempt before a later attempt')
            attempts.append(dict(number=number, state='unsealed', run_id=marker['run_id']))
            continue
        reservations = EXPENSES.get(marker['run_id'], [])
        audit, packet = episode(folder, domain.name, task, arm, REG, ANNOTATIONS, reservations)
        require(marker['run_id'] == audit['run_id'], 'Attempt marker differs from journal')
        if packet:
            packets.append(packet)
        costs = [Decimal(x['cost']) for x in reservations if x['cost'] is not None]
        held = [Decimal(x['reserved']) for x in reservations if x['cost'] is None]
        require(sum(costs, Decimal(0)) == Decimal(audit['reported_usd']) and
                len(reservations) == sum(x['http_calls'] for x in audit['billing'].values()),
                'Expense ledger differs from sealed native request/accounting totals')
        audit.update(number=number, state='sealed', held_usd=str(sum(held, Decimal(0))))
        attempts.append(audit)
    eligible = [a for a in attempts if a['state'] == 'sealed' and a['official_success'] is not None]
    require(len(eligible) <= 1 and (not eligible or eligible[0] is attempts[-1]), 'Additional attempts after grade')
    selected = eligible[0] if eligible else (attempts[-1] if attempts and attempts[-1]['state'] == 'sealed' else None)
    verified = REG['archive'][task]['customer_resolved']
    cluster = ('customer:' + REG['cases'][task]['customer']) if verified else 'task:' + task
    row = dict(benchmark=domain.name, task=task, arm=arm, verified_different_customer=verified, cluster=cluster,
               candidate_count=len(REG['candidates'][task]), source_run=REG['sources'][task]['run_id'],
               source_success=REG['sources'][task]['success'], selected_attempt=selected['number'] if selected else None,
               cutoff_kind=selected['cutoff']['kind'] if selected else ('unsealed' if attempts else 'not_started'),
               termination=selected['termination'] if selected else None, error=selected['error'] if selected else None,
               attempts=attempts, **dict.fromkeys((*BINARY, *EFFORT)))
    if selected:
        row.update(official_success=selected['official_success'], **selected['metrics'], **selected['effort'])
    return row, packets


def _lines(path, values):
    data = b''.join(canonical(v) + b'\n' for v in values)
    if path.exists():
        require(path.read_bytes() == data, f'Use a fresh analysis output directory; existing {path.name} differs')
    else:
        with path.open('xb') as stream:
            stream.write(data)
    return dict(path=path.name, sha256=digest(data))


def analyze(run, output, annotations, workers):
    summary = dict(format='optional-transfer-analysis/v1', study=run.name, domains={})
    rows, packets = [], []
    for bench in ('bank', 'airline'):
        domain = run/bench
        if not (domain/'registration.json').is_file():
            continue
        reg = read_json((domain/'registration.json').read_bytes())
        require(reg['benchmark'] == bench and reg['id'] == run.name and set(reg['arms']) == set(ARMS),
                'Unexpected registration identity')
        for label, key in [('archive', 'archive'), ('sources','sources'), ('banks','banks'),
                           ('candidate_order','candidates'), ('arm_order','arm_orders')]:
            require(reg['pins'][label+'_sha256'] == digest(canonical(reg[key])), 'Changed registration '+key)
        # A live study can finish another attempt while this read-only inspection runs.
        # Freeze the sealed files first so every included attempt has a complete expense snapshot.
        work = [_snapshot(domain, task, arm) for task in reg['tasks'] for arm in ARMS]
        expenses = read_run_reservations(domain/'expenses.jsonl')
        init = reg, annotations, expenses
        if workers == 1:
            _worker(*init)
            results = list(map(allocation, work))
        else:
            with ProcessPoolExecutor(max_workers=workers, initializer=_worker, initargs=init) as pool:
                results = list(pool.map(allocation, work))
        local = [row for row, _ in results]
        rows.extend(local)
        for _, cases in results:
            packets.extend(cases)
        seen = [a['run_id'] for r in local for a in r['attempts'] if a['state'] == 'sealed']
        sessions = [a['session_id'] for r in local for a in r['attempts'] if a['state'] == 'sealed']
        require(len(seen) == len(set(seen)) and len(sessions) == len(set(sessions)), 'Reused run or session')
        charges = [e for entries in expenses.values() for e in entries]
        info = dict(registration_sha256=digest(canonical(reg)), all_targets=domain_summary(local),
                    verified_targets=domain_summary([r for r in local if r['verified_different_customer']]),
                    unknown_customer_targets=domain_summary([r for r in local if not r['verified_different_customer']]),
                    costs=dict(all_attempts_reported_usd=str(sum((Decimal(e['cost']) for e in charges if e['cost'] is not None), Decimal(0))),
                               held_usd=str(sum((Decimal(e['reserved']) for e in charges if e['cost'] is None), Decimal(0))),
                               unpriced_requests=sum(e['cost'] is None for e in charges),
                               additional_runs_without_sealed_results=sorted(expenses.keys()-set(seen))))
        summary['domains'][bench] = info
    require(rows, 'No registered domain found')
    require(set(annotations) <= {p['case'] for p in packets}, 'Annotation outside this dataset')
    packets.sort(key=lambda p: p['case'])
    output.mkdir(parents=True, exist_ok=True)
    summary['rows'] = _lines(output/'rows.jsonl', rows)
    summary['advice_review_packets'] = _lines(output/'advice-review.jsonl', packets)
    summary['advice_review'] = dict(required=len(packets), reviewed=len(annotations), pending=len(packets)-len(annotations),
        rule='With no emitted substantive mutation or handoff, select the last eligible public worker turn that gives a concrete disposition, recommendation, commitment or the requested substantive information. Exclude greetings, requests for missing information and generic closings. Use none or ambiguous when appropriate.',
        annotation_format='JSON object keyed by case. Each value contains packet_sha256 (SHA-256 of canonical case JSON before newline), kind (final_advice/none/ambiguous), turn (int or null), and a verbatim quote for final_advice.')
    fixed(output/'summary.json', summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=Path('runs/optional-transfer-03'))
    parser.add_argument('--output', type=Path, required=True, help='New or identical output directory')
    parser.add_argument('--annotations', type=Path, help='Blinded public-dialogue annotations keyed by case')
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    require(args.workers >= 1, 'At least one offline evidence reader is required')
    annotations = read_json(args.annotations.read_bytes()) if args.annotations else {}
    summary = analyze(args.run, args.output, annotations, args.workers)
    print(json.dumps(dict(domains=list(summary['domains']), rows=summary['rows'],
                          public_dialogues_to_review=summary['advice_review']['pending'])))


if __name__ == '__main__':
    main()
