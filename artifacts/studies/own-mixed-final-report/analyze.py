"""Recompute the numbers in docs/reports/20261129-own-mixed-final-report.md.

Reads the published per-assignment rows. Behaviour and memo measures also read the local run
journals under runs/ and the memo texts under outputs/, when those folders exist. Writes nothing
and calls no model. Prints one JSON document. Python standard library only.

    python3 artifacts/studies/own-mixed-final-report/analyze.py > numbers.json
"""

import collections
import csv
import glob
import json
import math
import os
import random
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
FINAL = os.path.join(ROOT, "artifacts/studies/own-mixed-readers-final-01")
ROWS = os.path.join(FINAL, "reader-allocations.csv")
SUMMARY = os.path.join(FINAL, "summary.json")
ROUND1 = os.path.join(ROOT, "artifacts/studies/own-mixed-round1/writer-input-review.csv")
NOTES = os.path.join(ROOT, "outputs/own-mixed-writers-01/notes.csv")
RUNS = os.path.join(ROOT, "runs")

BENCH = ("bank", "retail", "airline", "bfcl")
TAU = ("bank", "retail", "airline")
BOOL = {"True": True, "False": False, "": None}
TRANSITION = {(True, True): "success_success", (True, False): "success_failure",
              (False, True): "failure_success", (False, False): "failure_failure"}
DRAWS, SEED = 5000, 20261118


# ---------------------------------------------------------------- basics

def num(value):
    return None if value in ("", None) else float(value)


def mean(values):
    values = list(values)
    return sum(values) / len(values) if values else float("nan")


def r4(value):
    return None if value is None or value != value else round(value, 4)


def load_rows():
    rows = list(csv.DictReader(open(ROWS, newline="")))
    for r in rows:
        r["ok"], r["fp"] = BOOL[r["success"]], BOOL[r["first_pass_success"]]
        body = (num(r["own_body_items_in_input"]) or 0) + (num(r["other_body_items_in_input"]) or 0)
        title = (num(r["own_title_items_in_input"]) or 0) + (num(r["other_title_items_in_input"]) or 0)
        asked = (num(r["emitted_memory_list"]) or 0) + (num(r["emitted_memory_get"]) or 0)
        if r["ok"] is None:
            r["exposure"] = "ungraded"
        elif r["reading_policy"] == "preload":
            r["exposure"] = "memo" if body > 0 else "preload_without_body"
        else:
            r["exposure"] = "no_memo" if body == 0 and title == 0 and asked == 0 else "lookup_attempted"
        r["unit"] = r["benchmark"] + ":" + r["task"]
        r["cluster"] = r["benchmark"] + ":" + r["memory_group"]
    return rows


def bootstrap(by_unit, cluster):
    """Equal weight per task; resample memo-sharing groups. Callers pass at least one task."""
    units = sorted(by_unit)
    groups = collections.defaultdict(list)
    for u in units:
        groups[cluster[u]].append(u)
    names = sorted(groups)
    rng = random.Random(SEED)
    sims = []
    for _ in range(DRAWS):
        total = count = 0
        for g in rng.choices(names, k=len(names)):
            for u in groups[g]:
                total += by_unit[u]
                count += 1
        sims.append(total / count)
    sims.sort()
    return mean(by_unit.values()), sims[int(0.025 * DRAWS)], sims[int(0.975 * DRAWS) - 1]


def paired(items, pick_a, pick_b, value=lambda x: 1.0 if x["ok"] else 0.0):
    """Mean over tasks of (task mean under a) - (task mean under b), tasks present in both."""
    a, b, cluster = collections.defaultdict(list), collections.defaultdict(list), {}
    for x in items:
        v = value(x)
        if v is None:
            continue
        cluster[x["unit"]] = x["cluster"]
        if pick_a(x):
            a[x["unit"]].append(v)
        elif pick_b(x):
            b[x["unit"]].append(v)
    units = sorted(set(a) & set(b))
    if not units:
        return None
    est, lo, hi = bootstrap({u: mean(a[u]) - mean(b[u]) for u in units}, cluster)
    return dict(tasks=len(units), a=r4(mean(mean(a[u]) for u in units)), b=r4(mean(mean(b[u]) for u in units)),
                diff=r4(est), low=r4(lo), high=r4(hi))


MEMO = lambda x: x["exposure"] == "memo"
NO_MEMO = lambda x: x["exposure"] == "no_memo"


def scopes(rows):
    out = {b: [r for r in rows if r["benchmark"] == b] for b in BENCH}
    out["tau"] = [r for r in rows if r["benchmark"] in TAU]
    return out


# ---------------------------------------------------------------- published rows only

def totals(rows):
    out = {}
    for b in BENCH:
        rs = [r for r in rows if r["benchmark"] == b]
        first = {r["task"]: r["fp"] for r in rs}
        graded = [r for r in rs if r["ok"] is not None]
        tr = collections.Counter(TRANSITION[r["fp"], r["ok"]] for r in graded)
        out[b] = dict(tasks=len(first), first_pass_graded=sum(v is not None for v in first.values()),
                      first_pass_success=sum(v is True for v in first.values()), assigned=len(rs), graded=len(graded),
                      success=sum(r["ok"] for r in graded), missing=len(rs) - len(graded), **tr)
    out["all"] = {k: sum(out[b].get(k, 0) for b in BENCH) for k in out["bank"]}
    return out


def exposure(rows):
    lookup = [r for r in rows if r["reading_policy"] != "preload"]
    observed = [r for r in lookup if r["worker_choices_complete"] == "True"]
    tried = [r for r in lookup if num(r["emitted_memory_list"]) or num(r["emitted_memory_get"])]
    preload = [r for r in rows if r["reading_policy"] == "preload"]
    return dict(
        preload_assigned=len(preload), preload_body_in_input=sum((num(r["own_body_items_in_input"]) or 0) > 0 for r in preload),
        lookup_assigned=len(lookup), lookup_observed=len(observed), lookup_tried=len(tried),
        lookup_body_in_input=sum((num(r["own_body_items_in_input"]) or 0) + (num(r["other_body_items_in_input"]) or 0) > 0 for r in observed),
        tried_by_benchmark_policy={f"{b}:{p}": n for (b, p), n in sorted(collections.Counter((r["benchmark"], r["reading_policy"]) for r in tried).items())},
        tried_graded=sum(r["ok"] is not None for r in tried), tried_success=sum(r["ok"] is True for r in tried))


def memo_effect(rows):
    out = {}
    for name, rs in scopes(rows).items():
        block = {}
        for label, sub in (("all", rs), ("first_success", [r for r in rs if r["fp"] is True]),
                           ("first_failure", [r for r in rs if r["fp"] is False])):
            block[label] = dict(
                memo_vs_none=paired(sub, MEMO, NO_MEMO),
                fact_vs_none=paired(sub, lambda x: MEMO(x) and x["writing_form"] == "fact", NO_MEMO),
                lesson_vs_none=paired(sub, lambda x: MEMO(x) and x["writing_form"] == "lesson", NO_MEMO),
                own_vs_none=paired(sub, lambda x: MEMO(x) and x["bank"] == "own", NO_MEMO),
                mixed_vs_none=paired(sub, lambda x: MEMO(x) and x["bank"] == "mixed", NO_MEMO),
                lesson_vs_fact=paired(sub, lambda x: MEMO(x) and x["writing_form"] == "lesson", lambda x: MEMO(x) and x["writing_form"] == "fact"),
                mixed_vs_own=paired(sub, lambda x: MEMO(x) and x["bank"] == "mixed", lambda x: MEMO(x) and x["bank"] == "own"),
                when_needed_vs_on_demand=paired(sub, lambda x: NO_MEMO(x) and x["reading_policy"] == "when-needed",
                                                lambda x: NO_MEMO(x) and x["reading_policy"] == "on_demand"))
        out[name] = block
    return out


def registered_contrasts():
    data = json.load(open(SUMMARY))
    count = collections.Counter()
    for b in BENCH:
        for c in data["benchmarks"][b]["contrasts"]:
            arms = (c["candidate"], c["control"], c["fixed_policy"])
            touches_preload = "preload" in " ".join(arms)
            lo, hi = c["official_success"]["shared_memory_groups"]["percentile_interval"]
            count[("memo_side" if touches_preload else "no_memo_both_sides") + (":excludes_zero" if lo > 0 or hi < 0 else ":includes_zero")] += 1
            if touches_preload and (lo > 0 or hi < 0):
                count[f"memo_side:excludes_zero:{b}"] += 1
    return dict(sorted(count.items()))


def baseline_gap(rows):
    """One no-memory first pass against the same task's no-memo second-pass sessions (exact conditional test)."""
    out = {}
    for b in BENCH:
        per, first = collections.defaultdict(list), {}
        for r in rows:
            if r["benchmark"] == b and NO_MEMO(r) and r["fp"] is not None:
                per[r["task"]].append(1 if r["ok"] else 0)
                first[r["task"]] = 1 if r["fp"] else 0
        observed = sum(first.values())
        expected = variance = 0.0
        for t, v in per.items():
            p = (sum(v) + first[t]) / (len(v) + 1)
            expected += p
            variance += p * (1 - p)
        out[b] = dict(tasks=len(per), first_pass_rate=r4(observed / len(per)), no_memo_rate=r4(mean(mean(v) for v in per.values())),
                      first_pass_success=observed, expected_if_exchangeable=round(expected, 1), z=round((observed - expected) / math.sqrt(variance), 2))
    return out


def net_counts(rows):
    out = {}
    for b in BENCH:
        per, first = collections.defaultdict(lambda: {"memo": [], "no_memo": []}), {}
        for r in rows:
            if r["benchmark"] == b and r["exposure"] in ("memo", "no_memo"):
                per[r["task"]][r["exposure"]].append(1 if r["ok"] else 0)
                first[r["task"]] = r["fp"]
        for flag, label in ((True, "first_success"), (False, "first_failure")):
            sessions = observed = expected = 0.0
            for t, d in per.items():
                if first[t] is flag and d["memo"] and d["no_memo"]:
                    sessions += len(d["memo"])
                    observed += sum(d["memo"])
                    expected += len(d["memo"]) * mean(d["no_memo"])
            out[f"{b}:{label}"] = dict(memo_sessions=int(sessions), observed_success=int(observed), expected_success=round(expected, 1),
                                       net=round(observed - expected, 1), no_memo_rate=r4(expected / sessions) if sessions else None)
    return out


def fisher(s1, n1, s2, n2):
    total, size = s1 + s2, n1 + n2
    prob = lambda x: math.comb(n1, x) * math.comb(n2, total - x) / math.comb(size, total)
    p0 = prob(s1)
    return sum(prob(x) for x in range(max(0, total - n2), min(n1, total) + 1) if prob(x) <= p0 + 1e-12)


def divergent_tasks(rows):
    out = {}
    for b in BENCH:
        per, first = collections.defaultdict(lambda: {"memo": [], "no_memo": []}), {}
        for r in rows:
            if r["benchmark"] == b and r["exposure"] in ("memo", "no_memo"):
                per[r["task"]][r["exposure"]].append(1 if r["ok"] else 0)
                first[r["task"]] = r["fp"]

        def verdict(m, u):
            if len(m) < 3 or len(u) < 6:
                return None
            if fisher(sum(m), len(m), sum(u), len(u)) > 0.10:
                return "similar"
            return "memo_better" if mean(m) > mean(u) else "memo_worse"

        found, usable = collections.defaultdict(list), 0
        for t, d in sorted(per.items()):
            v = verdict(d["memo"], d["no_memo"])
            if v is None:
                continue
            usable += 1
            if v != "similar":
                found[("first_success" if first[t] else "first_failure") + ":" + v].append(f"{t} ({sum(d['memo'])}/{len(d['memo'])} vs {sum(d['no_memo'])}/{len(d['no_memo'])})")
        rng, null = random.Random(SEED), []
        for _ in range(300):
            hits = 0
            for d in per.values():
                pool = d["memo"] + d["no_memo"]
                rng.shuffle(pool)
                hits += verdict(pool[:len(d["memo"])], pool[len(d["memo"]):]) in ("memo_better", "memo_worse")
            null.append(hits)
        out[b] = dict(tasks=usable, divergent=sum(len(v) for v in found.values()), expected_by_chance=round(mean(null), 1), cases=dict(found))
    return out


def efficiency(rows):
    cols = dict(tokens="reader_tokens", requests="reader_requests", customer_turns="reader_customer_turns",
                business_calls="reader_business_calls", worker_output_tokens="reader_worker_output_tokens")
    out = {}
    for b in BENCH:
        rs = [r for r in rows if r["benchmark"] == b]
        out[b] = {k: paired(rs, MEMO, NO_MEMO, value=lambda x, c=c: num(x[c])) for k, c in cols.items() if b != "bfcl" or k != "customer_turns"}
        for comp in ("own", "mixed"):
            g = [num(r["reader_tokens"]) for r in rs if MEMO(r) and r["bank"] == comp]
            out[b][f"mean_tokens_memo_{comp}"] = round(mean(g))
        out[b]["mean_tokens_no_memo"] = round(mean(num(r["reader_tokens"]) for r in rs if NO_MEMO(r)))
        out[b]["mean_usd_memo"] = round(mean(num(r["reader_usd"]) for r in rs if MEMO(r) and num(r["reader_usd"]) is not None), 6)
        out[b]["mean_usd_no_memo"] = round(mean(num(r["reader_usd"]) for r in rs if NO_MEMO(r) and num(r["reader_usd"]) is not None), 6)
    return out


def bfcl_calls(rows):
    first = {r["task"]: r for r in csv.DictReader(open(ROUND1, newline="")) if r["benchmark"] == "bfcl"}
    cells = collections.defaultdict(lambda: collections.defaultdict(list))
    tasks = collections.defaultdict(set)
    for r in rows:
        if r["benchmark"] != "bfcl" or r["exposure"] not in ("memo", "no_memo"):
            continue
        key = f"first_called={first[r['task']]['bfcl_call_present']}:first_ok={r['fp']}"
        called = 1 if r["bfcl_any_call"] == "True" else 0
        cells[key][r["exposure"]].append(called)
        tasks[key].add(r["task"])
        if MEMO(r):
            cells[key]["memo_" + r["writing_form"]].append(called)
            cells[key]["memo_" + r["bank"]].append(called)
    out: dict = {k: dict(tasks=len(tasks[k]), **{name: r4(mean(v)) for name, v in sorted(cells[k].items())},
                   memo_sessions=len(cells[k]["memo"]), no_memo_sessions=len(cells[k]["no_memo"])) for k in sorted(cells)}
    bf = [r for r in rows if r["benchmark"] == "bfcl"]
    out["no_call_needed"] = paired([r for r in bf if r["bfcl_expected_call"] == "False"], MEMO, NO_MEMO)
    out["call_needed"] = paired([r for r in bf if r["bfcl_expected_call"] == "True"], MEMO, NO_MEMO)
    out["questions"] = dict(no_call_needed=len({r["task"] for r in bf if r["bfcl_expected_call"] == "False"}),
                            call_needed=len({r["task"] for r in bf if r["bfcl_expected_call"] == "True"}))
    return out


def consistency(rows):
    out = {}
    for b in BENCH:
        per, first = collections.defaultdict(lambda: {"memo": [], "no_memo": []}), {}
        for r in rows:
            if r["benchmark"] == b and r["exposure"] in ("memo", "no_memo"):
                per[r["task"]][r["exposure"]].append(1 if r["ok"] else 0)
                first[r["task"]] = r["fp"]
        rng = random.Random(SEED)
        for flag, label in ((True, "first_success"), (False, "first_failure")):
            use = [d for t, d in per.items() if first[t] is flag and len(d["memo"]) == 4 and len(d["no_memo"]) >= 4]
            agree = mean(sum(d["memo"]) in (0, 4) for d in use)
            sims = [mean(sum(rng.sample(d["no_memo"], 4)) in (0, 4) for d in use) for _ in range(300)]
            out[f"{b}:{label}"] = dict(tasks=len(use), all_four_memo_sessions_agree=r4(agree), four_random_no_memo_sessions_agree=r4(mean(sims)))
    return out


def headroom(rows):
    out = {}
    for b in BENCH:
        per, first = collections.defaultdict(list), {}
        for r in rows:
            if r["benchmark"] == b and r["ok"] is not None and r["fp"] is not None:
                per[r["task"]].append(1 if r["ok"] else 0)
                first[r["task"]] = 1 if r["fp"] else 0
        c = collections.Counter()
        for t, v in per.items():
            every = v + [first[t]]
            c["always" if all(every) else "never" if not any(every) else "mixed"] += 1
            c["second_pass_has_success_and_failure"] += 0 < sum(v) < len(v)
        out[b] = dict(c)
    return out


def cases(rows):
    named = [("retail", "93"), ("retail", "0"), ("retail", "7"), ("retail", "111"), ("bank", "task_002"), ("bank", "task_031"),
             ("bank", "task_036"), ("airline", "22"), ("airline", "12"), ("airline", "14"), ("bfcl", "irrelevance_103"),
             ("bfcl", "irrelevance_101"), ("bfcl", "irrelevance_199")]
    out = {}
    for b, t in named:
        rs = [r for r in rows if r["benchmark"] == b and r["task"] == t]
        m, u = [r for r in rs if MEMO(r)], [r for r in rs if NO_MEMO(r)]
        out[f"{b}:{t}"] = dict(first_pass_success=rs[0]["fp"], memo=f"{sum(r['ok'] for r in m)}/{len(m)}", no_memo=f"{sum(r['ok'] for r in u)}/{len(u)}")
    return out


def added_memos(rows):
    first = {(r["benchmark"], r["task"]): r for r in csv.DictReader(open(ROUND1, newline=""))}
    out = {}
    for b in BENCH:
        rs = [r for r in rows if r["benchmark"] == b and MEMO(r)]
        added = {}
        for r in rs:
            if r["bank"] == "mixed":
                others = [s for s in json.loads(r["assigned_sources"]) if s != r["task"]]
                added[r["task"]] = sum(first[b, s]["final_result"] == "success" for s in others if (b, s) in first)
        for k in (0, 1, 2):
            out[f"{b}:added_successes={k}"] = paired([r for r in rs if added.get(r["task"]) == k], lambda x: x["bank"] == "mixed", lambda x: x["bank"] == "own")
    return out


# ---------------------------------------------------------------- local journals (conversation benchmarks)

def events(job):
    for line in open(os.path.join(job, "log.jsonl")):
        yield from json.loads(line)["events"]


def blob(base, ref):
    return json.load(open(os.path.join(base, ref["path"])))


def text_of(message):
    text = message.get("content") or ""
    if isinstance(text, list):
        text = " ".join(part.get("text", "") for part in text if isinstance(part, dict))
    return text


def conversation(job):
    """Messages of the last worker request plus the last worker response."""
    started, last = {}, None
    for e in events(job):
        p = e["payload"]
        if e["type"] == "model.request_started" and p.get("actor_role") == "worker":
            started[p["request_id"]] = p
        elif e["type"] == "model.request_finished" and p["request_id"] in started:
            last = (started[p["request_id"]], p)
    if last is None:
        raise ValueError(f"No finished worker request in {job}")
    request, finished = last
    body = blob(job, request["request_ref"])
    body = body.get("body") or body
    messages = list(body["messages"])
    if finished.get("response_ref"):
        response = blob(job, finished["response_ref"])
        response = response.get("body") or response
        try:
            messages.append(response["choices"][0]["message"])
        except (KeyError, IndexError, TypeError):
            pass
    return messages


LOOKUP = ("get", "grep", "list_", "search_", "find_", "calculate", "think", "memory_", "unlock_", "log_verification")


def session(job):
    messages = conversation(job)
    calls, said, customer_turns, memo = [], [], 0, None
    for i, m in enumerate(messages):
        role, text = m.get("role"), text_of(m)
        if role == "assistant":
            for tc in m.get("tool_calls") or []:
                calls.append((i, customer_turns, tc["function"]["name"], tc["function"]["arguments"]))
            if text:
                said.append(text)
        elif role == "user":
            if i == 1 and text.startswith('{"items"'):
                memo = json.loads(text)["items"]      # the preloaded memo is a user-role message, not a customer turn
            else:
                customer_turns += 1
    return dict(calls=calls, said=said, customer_turns=customer_turns, memo=memo,
                source_text="\n".join([text_of(m) for m in messages[1:]] + [a for _, _, _, a in calls]))


def changes(s):
    """State-changing or terminal calls: everything except lookups, calculators and the verification log (my classification)."""
    out = []
    for i, turn, name, args in s["calls"]:
        if name.startswith(LOOKUP):
            continue
        try:
            parsed = json.loads(args)
        except ValueError:
            parsed = args
        if name == "call_discoverable_agent_tool" and isinstance(parsed, dict):
            name, parsed = "discoverable:" + parsed.get("agent_tool_name", ""), parsed.get("arguments", "")
        elif name == "transfer_to_human_agents" and isinstance(parsed, dict):
            parsed = {"reason": parsed.get("reason")}      # the free-text summary differs every time
        out.append((i, turn, name, json.dumps(parsed, sort_keys=True, ensure_ascii=False)))
    return out


def collect_sessions(rows):
    by_run = {(r["benchmark"], r["reader_run"]): r for r in rows if r["reader_run"]}
    second, first = [], {}
    for b in TAU:
        base = f"{RUNS}/own-mixed-{b}-01"
        paths = sorted(glob.glob(f"{base}/task-*--to--*/solve*/allocations.json"))
        paths += glob.glob(f"{base}/reader-batches/*/supplements/*/**/allocations.json", recursive=True)
        for path in paths:
            for row in json.load(open(path)):
                r = by_run.get((b, row.get("run_id")))
                if r is None or r["exposure"] not in ("memo", "no_memo"):
                    continue
                s = session(os.path.join(os.path.dirname(path), row["directory"]))
                s.update(row=r, unit=r["unit"], cluster=r["cluster"], ok=r["ok"], fp=r["fp"], exposure=r["exposure"],
                         form=r["writing_form"], composition=r["bank"], benchmark=b, task=r["task"])
                second.append(s)
        sources = {}
        if b in ("bank", "retail"):       # first passes recovered after provider errors live in their own folders
            for src in json.load(open(f"{RUNS}/own-mixed-source-ungraded-01/{b}/effective-sources.json"))["sources"]:
                if src.get("folder") and not src.get("missing"):
                    sources[src["task"]] = (os.path.join(ROOT, src["folder"]), src["run_id"])
        else:
            for path in glob.glob(f"{base}/task-*__source-1/source/allocations.json"):
                for row in json.load(open(path)):
                    if (row.get("result") or {}).get("grading_status") == "graded":
                        sources[row["task_id"]] = (os.path.dirname(path), row["run_id"])
        for task, (folder, run_id) in sources.items():
            row, = [x for x in json.load(open(os.path.join(folder, "allocations.json"))) if x.get("run_id") == run_id]
            first[b, task] = session(os.path.join(folder, row["directory"]))
    for s in second:
        f = first[s["benchmark"], s["task"]]
        mine, theirs = {(n, a) for _, _, n, a in changes(s)}, {(n, a) for _, _, n, a in changes(f)}
        acts = lambda pairs: {p for p in pairs if p[0] != "transfer_to_human_agents"}
        s["identical_changes"] = 1.0 if mine == theirs else 0.0
        s["first_changed"] = bool(acts(theirs))
        s["first_transferred"] = theirs != acts(theirs)
        s["transferred"] = 1.0 if mine != acts(mine) else 0.0
        if acts(mine) == acts(theirs):
            s["category"] = "same" if s["first_transferred"] == bool(s["transferred"]) else "same_but_transfer_differs"
        elif not acts(mine):
            s["category"] = "no_change"
        elif not acts(theirs):
            s["category"] = "new_change"
        else:
            s["category"] = "different_change"
        s["no_change"] = 1.0 if s["category"] == "no_change" else 0.0
        s["lookups"] = float(sum(name.startswith(LOOKUP) for _, _, name, _ in s["calls"]))
        acted = [c for c in changes(s) if c[2] != "transfer_to_human_agents"]
        s["turns_before_first_change"] = float(acted[0][1]) if acted else None
        s["first_tools"] = sorted({n for _, _, n, _ in changes(f) if n != "transfer_to_human_agents"})
    return second, first


def behaviour(second):
    out = dict(categories={}, paired={})
    for b in TAU:
        for tr in TRANSITION.values():
            for ex in ("memo", "no_memo"):
                g = [s for s in second if s["benchmark"] == b and TRANSITION[s["fp"], s["ok"]] == tr and s["exposure"] == ex]
                c = collections.Counter(s["category"] for s in g)
                out["categories"][f"{b}:{tr}:{ex}"] = dict(sessions=len(g), **{k: r4(c[k] / len(g)) for k in sorted(c)}) if g else None
        rs = [s for s in second if s["benchmark"] == b]
        block = {}
        for label, sub in (("all", rs), ("first_success", [s for s in rs if s["fp"] is True]), ("first_failure", [s for s in rs if s["fp"] is False])):
            block[label] = dict(
                identical_changes=paired(sub, MEMO, NO_MEMO, value=lambda s: s["identical_changes"]),
                transfers_again_when_first_pass_transferred=paired([s for s in sub if s["first_transferred"]], MEMO, NO_MEMO, value=lambda s: s["transferred"]),
                no_change_when_first_pass_changed=paired([s for s in sub if s["first_changed"]], MEMO, NO_MEMO, value=lambda s: s["no_change"]),
                no_change_fact=paired([s for s in sub if s["first_changed"]], lambda s: MEMO(s) and s["form"] == "fact", NO_MEMO, value=lambda s: s["no_change"]),
                no_change_lesson=paired([s for s in sub if s["first_changed"]], lambda s: MEMO(s) and s["form"] == "lesson", NO_MEMO, value=lambda s: s["no_change"]),
                lookups=paired(sub, MEMO, NO_MEMO, value=lambda s: s["lookups"]),
                lookups_fact=paired(sub, lambda s: MEMO(s) and s["form"] == "fact", NO_MEMO, value=lambda s: s["lookups"]),
                lookups_lesson=paired(sub, lambda s: MEMO(s) and s["form"] == "lesson", NO_MEMO, value=lambda s: s["lookups"]),
                customer_turns_before_first_change=paired(sub, MEMO, NO_MEMO, value=lambda s: s["turns_before_first_change"]))
        out["paired"][b] = block
    return out


def retail_refusals(second):
    """Retail tasks whose first pass succeeded with a state change: sessions that changed nothing."""
    base = [s for s in second if s["benchmark"] == "retail" and s["fp"] is True and s["first_changed"]]
    who = dict(no_memo=NO_MEMO, fact=lambda s: MEMO(s) and s["form"] == "fact", lesson=lambda s: MEMO(s) and s["form"] == "lesson")
    short = lambda tools: "+".join(t.replace("_delivered_order_items", "").replace("_pending_order", "").replace("_items", "") for t in tools)
    out: dict = dict(by_action={}, success={})
    for kind in ("exchange", "modify", "cancel", "return"):
        row = {}
        for name, pick in who.items():
            g = [s for s in base if pick(s) and short(s["first_tools"]) == kind]
            row[name] = f"{int(sum(s['no_change'] for s in g))}/{len(g)}"
        out["by_action"][kind] = row
    everything = [s for s in second if s["benchmark"] == "retail" and s["fp"] is True]
    for name, pick in who.items():
        g = [s for s in everything if pick(s)]
        acted = [s for s in g if not s["no_change"]]
        out["success"][name] = dict(sessions=len(g), success=r4(mean(s["ok"] for s in g)), no_change=int(sum(s["no_change"] for s in g)),
                                    success_when_no_change=r4(mean(s["ok"] for s in g if s["no_change"])), success_when_acted=r4(mean(s["ok"] for s in acted)))
    acted = [s for s in everything if not s["no_change"]]
    out["excluding_no_change"] = dict(fact=paired(acted, who["fact"], NO_MEMO), lesson=paired(acted, who["lesson"], NO_MEMO))
    quote = re.compile(r"[^.\n]*\balready\b[^.\n]*\.")
    out["quotes"] = []
    for s in base:
        if MEMO(s) and s["no_change"] and s["task"] in ("7", "0", "61") and s["form"] == "fact":
            hit = next((quote.search(t) for t in s["said"] if quote.search(t)), None)
            if hit:
                out["quotes"].append(dict(task=s["task"], condition=s["row"]["condition"], run=s["row"]["reader_run"], said=hit.group(0).strip()[:260]))
    return out


def bank_new_attempts(second):
    out = {}
    for name, pick in (("no_memo", NO_MEMO), ("memo", MEMO)):
        g = [s for s in second if s["benchmark"] == "bank" and s["fp"] is False and pick(s)]
        new = [s for s in g if s["category"] == "new_change"]
        out[name] = dict(sessions=len(g), new_change_share=r4(len(new) / len(g)), success_within_new_change=r4(mean(s["ok"] for s in new)))
    return out


IDENTIFIER = re.compile(r"#W\d{7}|\b[a-z]+_[a-z]+_\d{4}\b|\b(?:credit_card|gift_card|paypal|certificate)_\d{5,8}\b|\b[\w.+-]+@[\w-]+\.[a-z]{2,}\b"
                        r"|\btxn_[0-9a-f]{8,}\b|\bcc_[0-9a-f]{6,}_\w+\b|\b\d{10}\b|\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{6}\b|\bHAT\d{3}\b")
CAUSE_UNKNOWN = re.compile(r"does(?: not|n.t) (?:identify|establish|specify|indicate|say|reveal|explain|state|show)[^.]{0,80}(?:why|reason|cause|which)"
                           r"|(?:reason|cause)[^.]{0,40}(?:unknown|unclear|not (?:specified|given|identified|provided|stated))|gives? no reason"
                           r"|no reason (?:is|was) (?:given|provided)|unknown whether", re.I)
ENDORSES = re.compile(r"\breasonable\b|\bappropriate(?:ly)?\b|consistent with|\bcorrect(?:ly)?\b|in line with|policy calls for|as required|was proper|properly", re.I)
TITLE_DONE = re.compile(r"\b(submitted|confirmed|completed|requested|processed|modified|cancel+ed|succeeded|successful(?:ly)?|filed|placed|updated|changed"
                        r"|exchanged|returned|booked|transferred|handoff|done)\b", re.I)


def memo_audit(second, first):
    notes = collections.defaultdict(dict)
    for n in csv.DictReader(open(NOTES, newline="")):
        notes[n["benchmark"], n["task"]][n["form"]] = n
    out = dict(identifiers={}, wording={}, title_completion={})
    for b in TAU:
        for form in ("fact", "lesson"):
            memos = tokens = absent = with_absent = 0
            missing = set()
            for (bb, task), forms in notes.items():
                if bb != b or (b, task) not in first or form not in forms:
                    continue
                found = set(IDENTIFIER.findall(forms[form]["title"] + " " + forms[form]["body"]))
                gone = {t for t in found if t not in first[b, task]["source_text"]}
                memos, tokens, absent, with_absent = memos + 1, tokens + len(found), absent + len(gone), with_absent + bool(gone)
                missing |= gone
            out["identifiers"][f"{b}:{form}"] = dict(memos=memos, identifiers=tokens, per_memo=round(tokens / memos, 1), not_in_source=absent,
                                                     memos_with_one_not_in_source=with_absent, examples=sorted(missing))
    for b in BENCH:
        for form in ("fact", "lesson"):
            for outcome in ("True", "False"):
                g = [f[form] for (bb, _), f in notes.items() if bb == b and form in f and f[form]["source_success"] == outcome]
                out["wording"][f"{b}:{form}:source_success={outcome}"] = dict(
                    memos=len(g), says_cause_unknown=r4(mean(bool(CAUSE_UNKNOWN.search(n["body"])) for n in g)),
                    endorsing_words=r4(mean(bool(ENDORSES.search(n["body"])) for n in g)))
    one_time = {"exchange_delivered_order_items", "modify_pending_order_items", "cancel_pending_order"}
    base = [s for s in second if s["benchmark"] == "retail" and s["fp"] is True and one_time & set(s["first_tools"])]
    rate = lambda g: dict(sessions=len(g), no_change=int(sum(s["no_change"] for s in g)), share=r4(mean(s["no_change"] for s in g)))
    done = lambda s: bool(TITLE_DONE.search(notes["retail", s["task"]][s["form"]]["title"]))
    out["title_completion"] = dict(
        no_memo=rate([s for s in base if NO_MEMO(s)]), lesson=rate([s for s in base if MEMO(s) and s["form"] == "lesson"]),
        fact=rate([s for s in base if MEMO(s) and s["form"] == "fact"]),
        fact_title_states_completion=rate([s for s in base if MEMO(s) and s["form"] == "fact" and done(s)]),
        fact_title_other=rate([s for s in base if MEMO(s) and s["form"] == "fact" and not done(s)]))
    # identifiers from the two added memos that reach a tool call
    known = collections.defaultdict(set)
    for (b, task), f in first.items():
        known[b, task] |= set(IDENTIFIER.findall(f["source_text"]))
    for s in second:
        if NO_MEMO(s):
            known[s["benchmark"], s["task"]] |= set(IDENTIFIER.findall(s["source_text"]))
    mixed = leaked = 0
    examples = []
    for s in second:
        if not (MEMO(s) and s["composition"] == "mixed" and s["memo"]):
            continue
        own = notes[s["benchmark"], s["task"]][s["form"]]["body"]
        others = [item for item in s["memo"] if item["body"] != own]
        if len(others) != len(s["memo"]) - 1:
            continue
        mixed += 1
        foreign = set().union(*[set(IDENTIFIER.findall(i["title"] + " " + i["body"])) for i in others]) - set(IDENTIFIER.findall(own)) - known[s["benchmark"], s["task"]]
        used = sorted(t for t in foreign if any(t in args for _, _, _, args in s["calls"]))
        if used:
            leaked += 1
            examples.append(dict(benchmark=s["benchmark"], task=s["task"], condition=s["row"]["condition"], identifiers=used, success=s["ok"]))
    out["added_memo_identifier_in_tool_call"] = dict(mixed_sessions=mixed, sessions=leaked, examples=examples)
    return out


# ---------------------------------------------------------------- local journals (BFCL) and record checks

def bfcl_journals(rows):
    published = {r["reader_run"]: r for r in rows if r["benchmark"] == "bfcl"}
    matched = identical = compared = 0
    fields = collections.Counter()
    asked = collections.Counter()
    for path in sorted(glob.glob(f"{RUNS}/own-mixed-bfcl-01/cohort/*/log.jsonl")):
        base, runs = os.path.dirname(path), collections.defaultdict(dict)
        for line in open(path):
            for e in json.loads(line)["events"]:
                run, p = runs[e.get("run_id")], e["payload"]
                if e["type"] == "run.started":
                    run.update(condition=e.get("condition_id"), task=p.get("task_ref", {}).get("sha256"))
                elif e["type"] == "model.request_started" and p.get("actor_role") == "worker" and "request" not in run:
                    run["request"] = os.path.join(base, p["request_ref"]["path"])
                elif e["type"] == "outcome.scored":
                    run["ok"] = p.get("official_success")
        by_task = collections.defaultdict(dict)
        for run_id, run in runs.items():
            if run_id in published:
                r = published[run_id]
                matched += run.get("condition") == r["condition"] and run.get("ok") == r["ok"]
                if (num(r["emitted_memory_list"]) or 0) > 0 and run.get("request"):
                    request = json.load(open(run["request"]))
                    request = request.get("body") or request
                    asked[[text_of(m) for m in request["messages"] if m["role"] == "user"][-1][:160]] += 1
            if run.get("request"):
                by_task[run["task"]][run["condition"]] = run["request"]
        for conditions in by_task.values():
            if "no_memory" not in conditions:
                continue
            a = json.load(open(conditions["no_memory"]))
            a = a.get("body") or a
            for arm in ("fact__on_demand__own", "fact__when-needed__own"):
                if arm not in conditions:
                    continue
                b = json.load(open(conditions[arm]))
                b = b.get("body") or b
                b_tools = [t for t in b.get("tools", []) if not t["function"]["name"].startswith("memory_")]
                same = all(a.get(k) == b.get(k) for k in set(a) | set(b) if k != "tools") and a.get("tools", []) == b_tools
                compared += 1
                identical += same
                fields[len(b.get("tools", [])) - len(a.get("tools", []))] += 1
    return dict(published_rows=len(published), rows_matching_journal=matched, first_pass_vs_lookup_requests_compared=compared,
                identical_except_memory_tools=identical, extra_tools_in_lookup_request=dict(fields),
                questions_where_memory_was_requested=dict(asked.most_common()))


def tau_records(rows):
    out = {}
    for b in TAU:
        slots = collections.defaultdict(list)
        base = f"{RUNS}/own-mixed-{b}-01"
        for path in sorted(glob.glob(f"{base}/task-*--to--*/solve*/allocations.json")):
            attempt = os.path.basename(os.path.dirname(path))
            order = int(attempt.rsplit("-", 1)[1]) if "retry" in attempt else 0
            for row in json.load(open(path)):
                slots[row["task_id"], row["arm"]].append((order, row))
        extra = {}
        for path in glob.glob(f"{base}/reader-batches/*/supplements/*/**/allocations.json", recursive=True):
            for row in json.load(open(path)):
                extra[row.get("run_id")] = row
        matched = first_graded = twice = total = 0
        for r in rows:
            if r["benchmark"] != b:
                continue
            total += 1
            attempts = sorted(slots.get((r["task"], r["condition"]), []), key=lambda x: x[0])
            graded = [row for _, row in attempts if (row.get("result") or {}).get("grading_status") == "graded"]
            twice += len(graded) > 1
            if not r["reader_run"]:
                matched += r["ok"] is None
                continue
            row = next((x for _, x in attempts if x.get("run_id") == r["reader_run"]), extra.get(r["reader_run"]))
            result = (row or {}).get("result") or {}
            native = result.get("official_success") if result.get("grading_status") == "graded" else None
            matched += native == r["ok"]
            first_graded += bool(graded) and graded[0].get("run_id") == r["reader_run"]
        out[b] = dict(rows=total, rows_matching_native_record=matched, slots_using_first_graded_attempt=first_graded, slots_graded_more_than_once=twice)
    return out


def main():
    rows = load_rows()
    summary = json.load(open(SUMMARY))["overall_accounting"]
    out = dict(
        inputs=dict(rows=os.path.relpath(ROWS, ROOT), bootstrap=dict(draws=DRAWS, seed=SEED, unit="memo-sharing group")),
        totals=totals(rows), exposure=exposure(rows), memo_effect=memo_effect(rows), registered_contrasts=registered_contrasts(),
        baseline_gap=baseline_gap(rows), net_counts=net_counts(rows), divergent_tasks=divergent_tasks(rows), efficiency=efficiency(rows),
        bfcl_calls=bfcl_calls(rows), consistency=consistency(rows), headroom=headroom(rows), cases=cases(rows), added_memos=added_memos(rows),
        spending_usd={k: v["reported_usd"] for k, v in summary["registration_stages"].items()} | {"total": summary["registration_total"]["reported_usd"]})
    if os.path.isdir(RUNS):
        second, first = collect_sessions(rows)
        out.update(journal_sessions=dict(second_pass=len(second), first_pass=len(first)), record_checks=dict(tau=tau_records(rows), bfcl=bfcl_journals(rows)),
                   behaviour=behaviour(second), retail_refusals=retail_refusals(second), bank_new_attempts=bank_new_attempts(second))
        if os.path.isfile(NOTES):
            out["memo_audit"] = memo_audit(second, first)
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
