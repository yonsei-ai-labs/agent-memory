"""Offline evidence for the registered A/B/C optional cross-task lookup study."""

from collections import Counter, defaultdict
from decimal import Decimal
from statistics import median

from agent_memory_eval.analysis.claim_evidence import paired_counts
from agent_memory_eval.analysis.cohort_bootstrap import CohortBootstrap, interval
from agent_memory_eval.analysis.efficiency import END_SIGNALS, episode_effort
from agent_memory_eval.analysis.recorded_decisions import RecordedDecisions, require
from agent_memory_eval.analysis.selection import worker_choices
from agent_memory_eval.contracts.core import canonical, digest, read_json
from agent_memory_eval.contracts.validation import validate_public_return
from agent_memory_eval.memory.tools import memory_tools
from agent_memory_eval.recording.batch import usage_from_events


ARMS = ('A', 'B', 'C')
LOOKUP = ('list_emitted', 'list_returned', 'list_ok', 'list_titles_returned', 'list_title_in_input',
          'get_emitted', 'get_returned', 'get_ok', 'get_body_returned', 'title_in_input',
          'body_in_input', 'body_before_handling', 'body_only_after_handling')
BINARY = ('official_success', *LOOKUP)
EFFORT = ('customer_turns', 'business_calls', 'http_calls', 'tokens', 'usd', 'memory_read_calls',
          'worker_requests', 'simulator_requests', 'native_steps')
AIRLINE_WRITES = {'book_reservation', 'cancel_reservation', 'send_certificate', 'update_reservation_baggages',
                  'update_reservation_flights', 'update_reservation_passengers'}
# Discoverable agent writes in the pinned banking toolkit. READ tools and the example placeholder are excluded.
BANK_WRITES = frozenset('''update_transaction_rewards_3847 file_credit_card_transaction_dispute_4829
file_debit_card_transaction_dispute_6281 set_debit_card_recurring_block_7382 order_replacement_credit_card_7291
log_credit_card_closure_reason_4521 apply_statement_credit_8472 apply_credit_card_account_flag_6147
close_credit_card_account_7834 pay_credit_card_from_checking_9182 submit_credit_limit_increase_request_7392
approve_credit_limit_increase_5847 deny_credit_limit_increase_5848 open_bank_account_4821 close_bank_account_7392
transfer_funds_between_bank_accounts_7291 apply_checking_account_credit_5829 apply_savings_account_credit_6831
submit_interest_discrepancy_report_7294 order_debit_card_5739 activate_debit_card_8291 activate_debit_card_8292
activate_debit_card_8293 close_debit_card_4721 freeze_debit_card_3892 unfreeze_debit_card_3893
clear_debit_card_fraud_alert_4892 reset_debit_card_pin_6284 change_debit_card_pin_6285
request_temporary_debit_card_limit_increase_8374'''.split())
BANK_HANDOFF = {'initial_transfer_to_human_agent_0218', 'initial_transfer_to_human_agent_1822',
                'emergency_credit_bureau_incident_transfer_1114'}


def operative(benchmark, call):
    """Classify an emitted, recognized business operation. Its eventual execution is a separate question."""
    fn = call['function']
    name = fn['name']
    if name == 'transfer_to_human_agents':
        return 'handoff', name
    if benchmark == 'airline' and name in AIRLINE_WRITES or benchmark == 'bank' and name == 'change_user_email':
        return 'mutation', name
    if benchmark == 'bank' and name == 'call_discoverable_agent_tool':
        try:
            args = read_json(fn['arguments'].encode())
        except ValueError:
            return None
        nested = args.get('agent_tool_name') if isinstance(args, dict) else None
        if isinstance(nested, str) and nested in BANK_WRITES | BANK_HANDOFF:
            return ('handoff' if nested in BANK_HANDOFF else 'mutation'), nested
    return None


def _notes(reg, task, recording):
    assignment = recording.state['assignments'][recording.run]
    lineage = recording.blobs.get(assignment['ordered_writer_sources_ref'])
    sources = reg['candidates'][task]
    require(task not in sources and len(sources) == len(set(sources)) and
            [entry['task_id'] for entry in lineage] == sources, 'Wrong other-task pool or order')
    notes, items = {}, []
    for entry in lineage:
        donor = entry['task_id']
        bank = reg['banks'][donor]
        require(all(entry[k] == bank[k] for k in ('run_id', 'snapshot_id', 'journal_sha256', 'source_run_id',
                    'public_context_sha256', 'source_log_sha256')) and
                entry['heads'] == [[i['id'], i['version']] for i in bank['items']], 'Wrong sealed writer lineage')
        for item in bank['items']:
            require(item['id'] not in notes, 'Duplicate note ID')
            notes[item['id']] = dict(donor=donor, writer_run=entry['run_id'], source_run=entry['source_run_id'],
                                     writer_log_sha256=entry['journal_sha256'], version=item['version'], title=item['title'],
                                     body_sha256=digest(item['body'].encode()), source_journal=reg['sources'][donor]['journal'],
                                     source_success=reg['sources'][donor]['success'])
            items.append(item)
    require(recording.items == items, 'Installed notes differ from the registered ordered writer items')
    return notes


def _public_words(content):
    if not isinstance(content, str):
        return ''
    try:
        value = read_json(content.encode())
    except ValueError:
        return content.strip()
    if isinstance(value, dict) and isinstance(value.get('message'), str):
        return value['message'].strip()
    return content.strip()


def _speech_packet(run, choices, messages):
    """Mask arm, task, retrieval, outcome and note identity. Only native public turns can be annotated."""
    speech = [(s['request_id'], s['response']['content']) for s in choices if s['choice'] == 'public_message'
              and _public_words(s['response']['content']) not in END_SIGNALS]
    dialogue, ids = [], {}
    cursor = 0
    customer_spoke = False
    for index, msg in enumerate(messages):
        words = _public_words(msg.get('content'))
        role = msg['role']
        if role not in {'assistant', 'user'} or msg.get('tool_calls') or not words or words in END_SIGNALS:
            continue
        turn = dict(turn=index, role=role, text=words)
        if role == 'user':
            customer_spoke = True
        if customer_spoke and role == 'assistant' and cursor < len(speech) and speech[cursor][1] == msg.get('content'):
            ids[index] = speech[cursor][0]
            turn['eligible'] = True
            cursor += 1
        dialogue.append(turn)
    if cursor != len(speech):
        return None, None
    if not ids:
        return None, ids
    packet = dict(case=digest(canonical(['optional-transfer-final-advice/v1', run]))[:20], dialogue=dialogue)
    return packet, ids


def _cutoff(benchmark, choices, result, messages, annotations):
    for step in choices:
        # A missing model response earlier in the sequence may hide an earlier operative choice.
        if step['status'] != 'response' and step['delivery'] != 'not_submitted':
            return dict(kind='unobserved_response', request_id=None), None
        for call in (step['response'] or {}).get('tool_calls') or []:
            action = operative(benchmark, call)
            if action:
                kind, operation = action
                return dict(kind=kind, operation=operation, call_id=call['id'], request_id=step['request_id']), None
    if result['termination_reason'] not in {'agent_stop', 'user_stop'} or not messages:
        return dict(kind='no_observed_terminal_decision', request_id=None), None
    packet, ids = _speech_packet(result['run_id'], choices, messages)
    if ids is None:
        return dict(kind='public_speech_alignment_unknown', request_id=None), None
    if not packet:
        return dict(kind='no_eligible_public_speech', request_id=None), None
    key = packet['case']
    annotation = annotations.get(key)
    if annotation is None:
        return dict(kind='final_advice_review_pending', case=key, request_id=None), packet
    require(annotation['packet_sha256'] == digest(canonical(packet)), 'Final-advice annotation cites another transcript')
    turn = annotation['turn']
    if turn is None:
        require(annotation['kind'] in {'none', 'ambiguous'}, 'Missing advice annotation disposition')
        return dict(kind='reviewed_' + annotation['kind'], case=key, request_id=None), packet
    text = next((t['text'] for t in packet['dialogue'] if t['turn'] == turn), '')
    require(annotation['kind'] == 'final_advice' and type(turn) is int and turn in ids and
            annotation.get('quote') and annotation['quote'] in text, 'Final-advice citation is absent from the public turn')
    return dict(kind='final_advice', case=key, request_id=ids[turn], quote=annotation['quote'], turn=turn), packet


def _lookup(choices, cutoff, recording, notes, complete):
    counts = Counter()
    reads, observed, uncertain = [], [], set()
    before = True
    fields_before = set()
    for step in choices:
        rid = step['request_id']
        responded = step['status'] == 'response'
        for field in step['visible_memory']:
            via, prop, item = field['via'], field['field'], field['item_id']
            require(via in {'list', 'get'} and item in notes and field['version_id'] == notes[item]['version'],
                    'Unexpected worker memory source')
            require(prop in {'title', 'body'} and (prop != 'body' or via == 'get'), 'Unexpected exposed field')
            metrics = ['body_in_input' if prop == 'body' else 'title_in_input']
            if prop == 'title' and via == 'list':
                metrics.append('list_title_in_input')
            if responded:
                observed.append(dict(request_id=rid, request_sha256=step['request_ref']['sha256'], via=via,
                                     field=prop, item_id=item, producer_event=field['producer_event']))
                counts.update(metrics)
                if before and prop == 'body':
                    fields_before.add(item)
            elif step['delivery'] != 'not_submitted':
                uncertain.update(metrics)
        for read in step['reads']:
            op = read['name'].removeprefix('memory_')
            counts[op + '_emitted'] += 1
            returned = read['returned']
            detail = dict(request_id=rid, response_sha256=step['response_ref']['sha256'], op=op,
                          arguments=read['arguments'], requested_item_id=read.get('requested_item_id'), returned=returned)
            if returned is not None:
                counts[op + '_returned'] += 1
                payload = recording.events[returned['event']]['payload']
                wire = recording.blobs.get(payload['result_ref'])
                validate_public_return(wire, payload)
                detail['result_sha256'] = payload['result_ref']['sha256']
                answer = read_json(wire['content'].encode())
                detail['error'] = answer.get('error')
                public = answer.get('items', [answer['item']] if 'item' in answer else [])
                for value in public:
                    version = recording.versions[value['id'], value['version']]
                    require(all(version[k] == v for k, v in value.items()), 'Changed public note field in return')
                if returned['status'] == 'ok':
                    counts[op + '_ok'] += 1
                for entry in returned['items']:
                    if op == 'list' and 'title' in entry['fields']:
                        counts['list_titles_returned'] += 1
                    if op == 'get' and 'body' in entry['fields']:
                        counts['get_body_returned'] += 1
            reads.append(detail)
        if rid == cutoff['request_id']:
            before = False
    require(before == (cutoff['request_id'] is None), 'Unknown measured business cutoff')
    matched = {r['returned']['event'] for r in reads if r['returned']}
    require(matched == {e['event_id'] for e in recording.of_type('memory.returned')}, 'Unmatched memory return')
    measured = {k: True if counts[k] else False if complete and k not in uncertain else None for k in LOOKUP}
    measured['body_before_handling'] = bool(fields_before) if cutoff['request_id'] else None
    measured['body_only_after_handling'] = None
    if cutoff['request_id'] and (fields_before or measured['body_in_input'] is not None):
        measured['body_only_after_handling'] = bool(measured['body_in_input'] and not fields_before)
    touched = {f['item_id'] for f in observed} | {i['item_id'] for r in reads if r['returned'] for i in r['returned']['items']}
    touched.update(r['requested_item_id'] for r in reads if r['requested_item_id'] in notes)
    return dict(metrics=measured, counts=dict(counts), reads=reads, inputs=observed,
                body_items_before_handling=sorted(fields_before) if cutoff['request_id'] else None,
                touched_notes={i: notes[i] for i in sorted(touched)})


def _inspection(recording, choices, observed):
    """One item text per read note and subsequent public decisions for qualitative inspection."""
    bodies = {f['item_id'] for f in observed if f['field'] == 'body'}
    if not bodies:
        return None
    first = next(f['request_id'] for f in observed if f['field'] == 'body')
    index = next(i for i, s in enumerate(choices) if s['request_id'] == first)
    timeline = []
    for s in choices[index:]:
        msg = s['response'] or {}
        calls = [c['function'] for c in msg.get('tool_calls') or [] if not c['function']['name'].startswith('memory_')]
        words = _public_words(msg.get('content'))
        if calls or words:
            last_user = next((p['text'] for p in reversed(s['public_inputs']) if p['role'] == 'user'), None)
            timeline.append(dict(request_id=s['request_id'], request_sha256=s['request_ref']['sha256'],
                                 last_customer_input=last_user, text=words, business_calls=calls))
    return dict(first_body_input=first, notes=[item for item in recording.items if item['id'] in bodies],
                subsequent_worker_actions=timeline)


def _malformed_calls(choices):
    problems = []
    for step in choices:
        for index, call in enumerate((step['response'] or {}).get('tool_calls') or []):
            fn = call['function']
            text = fn['arguments']
            try:
                value = read_json(text.encode())
            except ValueError as error:
                reason = type(error).__name__
            else:
                if isinstance(value, dict):
                    continue
                reason = 'not_an_object'
            problems.append(dict(request_id=step['request_id'], response_sha256=step['response_ref']['sha256'],
                                 call_id=call['id'], name=fn['name'], reason=reason, argument_chars=len(text),
                                 arguments_sha256=digest(text.encode()),
                                 pointer=f'/choices/0/message/tool_calls/{index}/function/arguments'))
    return problems


def episode(folder, benchmark, task, arm, reg, annotations, reservations):
    result = read_json((folder / 'result.json').read_bytes())
    require((result['task_id'], result['arm']) == (task, arm), 'Result belongs to another allocation')
    directory = folder if (folder / 'log.jsonl').is_file() else folder / 'journal'
    rec = RecordedDecisions(directory, result['run_id'], result['log_sha256'])
    assigned = rec.state['assignments'][rec.run]
    grade, = rec.of_type('outcome.scored')
    native, = [e['payload'] for e in rec.of_type('business.transition') if e['payload'].get('origin') == 'forms.native_result']
    require((assigned['task_id'], assigned['arm']) == (task, arm) and len(rec.of_type('run.ended')) == 1 and
            grade['payload']['official_success'] is result['official_success'] and
            grade['payload']['grading_status'] == result['grading_status'] and
            all(native[k] == result[k] for k in ('native_report_ref', 'partial_trajectory_ref', 'termination_reason', 'error_code')),
            'Result differs from sealed journal')
    notes = _notes(reg, task, rec)
    choices = worker_choices(directory, run_id=rec.run, evidence=(rec.scan, None, None))['choices']
    if choices:
        first = choices[0]
        opening = rec.blobs.get(first['request_ref'])
        expected_tools = memory_tools(['memory_list', 'memory_get'], page_size=reg['max_page_size'],
                                      read_descriptions=reg['arms'][arm])
        require(opening['tools'][-2:] == expected_tools and not first['visible_memory'] and
                first['request_ref']['sha256'] == result['first_worker_request_sha256'], 'Wrong first lookup wire')
        opening['tools'] = opening['tools'][:-2]
        require(digest(canonical(opening)) == reg['sources'][task]['first_worker_request_sha256'],
                'Treatment-projected worker opening differs from R1')
        control, = [e['payload'] for e in rec.of_type('business.transition')
                    if e['payload'].get('origin') == 'matched_trial.native_control']
        receipt = rec.blobs.get(control['receipt_ref'])
        source = reg['sources'][task]
        require(receipt['source_run_id'] == source['run_id'] and receipt['source_log_sha256'] == source['log_sha256']
                and receipt['registration_sha256'] == digest(canonical(reg))
                and receipt['native_sha256'] == control['control_ref']['sha256'] == reg['cases'][task]['native_sha256'],
                'Native controls differ from the registered target opening')
    trace_complete = bool(choices) and all(s['status'] == 'response' or s['delivery'] == 'not_submitted' for s in choices)
    # A truncated or technically interrupted session does not yield a negative full-episode observation.
    complete = trace_complete and result['grading_status'] == 'graded'
    ref = native['native_report_ref'] or native['partial_trajectory_ref']
    report = rec.blobs.get(ref) if ref else []
    messages = report['messages'] if isinstance(report, dict) else report
    cutoff, packet = _cutoff(benchmark, choices, result, messages, annotations)
    evidence = _lookup(choices, cutoff, rec, notes, complete)
    effort = episode_effort({'result': result}, messages, choices)
    effort.update(worker_requests=result['requests_by_role']['worker'],
                  simulator_requests=result['requests_by_role']['user_simulator'], native_steps=result['native_steps'])
    billing = usage_from_events(rec.events.values(), reservations=reservations)
    cost = sum((Decimal(cell['reported_usd']) for cell in billing.values()), Decimal(0))
    require(cost == Decimal(result['reported_cost_usd_decimal']), 'Reported charge differs from native journal')
    return dict(run_id=rec.run, session_id=result['session_id'], log_sha256=result['log_sha256'],
                first_worker_request_sha256=result['first_worker_request_sha256'], official_success=result['official_success'],
                termination=result['termination_reason'], error=result['error_code'], observed_coverage=complete,
                partial_trajectory_ref=native['partial_trajectory_ref'], malformed_worker_calls=_malformed_calls(choices),
                cutoff=cutoff, effort=effort, billing=billing, reported_usd=str(cost),
                inspection=_inspection(rec, choices, evidence['inputs']), **evidence), packet


def _binary_rate(values):
    known = [v for v in values if v is not None]
    return dict(assigned=len(values), observed=len(known), yes=sum(known), no=len(known)-sum(known),
                missing=len(values)-len(known), rate=sum(known)/len(known) if known else None)


def _binary_pair(pairs, key, bootstrap):
    values = [(new[key], old[key]) for new, old in pairs]
    counts = paired_counts(values)
    groups = defaultdict(list)
    lo = hi = 0
    for (new, old), (n, o) in zip(pairs, values, strict=True):
        lo += (0 if n is None else n) - (1 if o is None else o)
        hi += (1 if n is None else n) - (0 if o is None else o)
        if n is not None and o is not None:
            groups[new['cluster']].append(int(n)-int(o))
    total = len(values)
    both = total - counts['missing']
    ci = interval(bootstrap.estimates(groups), len(groups))
    return dict(**counts, complete_pairs=both, delta=(counts['gain']-counts['loss'])/both if both else None,
                missing_bounds=[lo/total, hi/total] if total else None, observed_clusters=len(groups), **ci)


def _number_summary(values):
    known = [float(v) for v in values if v is not None]
    return dict(n=len(known), missing=len(values)-len(known), mean=sum(known)/len(known) if known else None,
                median=median(known) if known else None)


def _effort_delta(pairs):
    return {k: _number_summary([(float(n[k])-float(o[k])) if n[k] is not None and o[k] is not None else None
                                for n, o in pairs]) for k in EFFORT}


def domain_summary(rows):
    by_arm = {a: {r['task']: r for r in rows if r['arm'] == a} for a in ARMS}
    require(by_arm['A'].keys() == by_arm['B'].keys() == by_arm['C'].keys(), 'Missing assigned rows in an arm')
    arms = {}
    for arm, tasks in by_arm.items():
        selected = list(tasks.values())
        arms[arm] = dict(metrics={k: _binary_rate([r[k] for r in selected]) for k in BINARY},
                         effort={k: _number_summary([r[k] for r in selected]) for k in EFFORT},
                         cutoff_kinds=dict(Counter(r['cutoff_kind'] for r in selected)),
                         r1_to_reader=paired_counts((r['official_success'], r['source_success']) for r in selected),
                         terminations=dict(Counter(r['termination'] or 'unavailable' for r in selected)),
                         technical_errors=dict(Counter(r['error'] for r in selected if r['error'])))
    bootstrap = CohortBootstrap(r['cluster'] for r in rows)
    contrasts = {}
    for new, old in (('B', 'A'), ('C', 'B'), ('C', 'A')):
        pairs = [(r, by_arm[old][task]) for task, r in by_arm[new].items()]
        successes = [(n, o) for n, o in pairs if n['official_success'] and o['official_success']]
        contrasts[f'{new}_minus_{old}'] = dict(metrics={k: _binary_pair(pairs, k, bootstrap) for k in BINARY},
                                               effort_delta=_effort_delta(pairs),
                                               joint_success_effort_delta=_effort_delta(successes))
    return dict(targets=len(by_arm['A']), assigned=len(rows), arms=arms, contrasts=contrasts,
                bootstrap=dict(bootstrap.design(), unit='target_customer_or_unresolved_target_singleton'))
