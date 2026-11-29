"""Rebuild the 72 assigned results and paired contrasts from sealed records without model calls."""
from collections import Counter, defaultdict
import csv
from decimal import Decimal
from io import StringIO
from pathlib import Path

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import canonical, digest
from agent_memory_eval.contracts.validation import ROOT
from agent_memory_eval.models.expense_ledger import read_run_reservations
from agent_memory_eval.study.records import fixed, read
from agent_memory_eval.recording.journal import sync_directory


NAME = "new-customer-memory-selection-01"
ARMS = ("none", "recent", "select")


def paired(rows, treatment, control):
    pairs = defaultdict(dict)
    for r in rows:
        pairs[(r["domain"], r["task"], r["repeat"])][r["arm"]] = r["correct"]
    counts = Counter()
    per_customer = defaultdict(list)
    minimum = maximum = 0
    for (domain, task, _rep), pair in pairs.items():
        t, c = pair[treatment], pair[control]
        minimum += int(t or False) - int(True if c is None else c)
        maximum += int(True if t is None else t) - int(c or False)
        if t is None or c is None:
            counts["missing"] += 1
        else:
            per_customer[(domain, task)].append(int(t) - int(c))
            counts[{(True, True): "both_correct", (False, False): "both_wrong",
                    (True, False): "gain", (False, True): "loss"}[t, c]] += 1
    differences = [sum(v) / len(v) for v in per_customer.values()]
    n = len(pairs)
    return dict(assigned_pairs=n, complete_pairs=n-counts["missing"], observed_customers=len(differences),
                **{k: counts[k] for k in ("gain", "loss", "both_correct", "both_wrong", "missing")},
                paired_pp=100*sum(differences)/len(differences) if differences else None,
                missing_range_pp=[100*minimum/n, 100*maximum/n])


def summarize(rows):
    result = {}
    for name, group in [("all", rows)] + [(dom, [r for r in rows if r["domain"] == dom]) for dom in ("retail", "airline")]:
        arms = {}
        for arm in ARMS:
            samples = [r for r in group if r["arm"] == arm]
            observed = [r for r in samples if r.get("episode_sha256")]
            arms[arm] = dict(assigned=len(samples), graded=sum(r["correct"] is not None for r in samples),
                             correct=sum(r["correct"] is True for r in samples), observed=len(observed),
                             db_match=sum(r["db_match"] for r in observed),
                             opportunity=sum(r["opportunity"] for r in observed), exposed=sum(r["exposed"] for r in observed),
                             states=dict(Counter(r["selection_status"] for r in observed)),
                             chosen=dict(Counter(str(r["chosen"]) for r in observed if r["chosen"] is not None)),
                             business_calls=sum(r["business_calls"] for r in observed),
                             customer_turns=sum(r["customer_turns"] for r in observed))
        result[name] = dict(arms=arms, differences={a+"-"+b:paired(group,a,b) for a,b in
                                                    [("select","recent"),("select","none"),("recent","none")]})
    return result


def main():
    study = ROOT / "runs" / NAME
    reg = read(study / "registration.json")
    rows = []
    first_wires = defaultdict(set)
    usage = defaultdict(Counter)
    for block in reg["slots"]:
        for arm in block["arms"]:
            path = study / block["domain"] / block["task"] / str(block["repeat"]) / arm
            r = read(path / "result.json")
            attempt = path / f"attempt-{r['attempt']}"
            if r.get("episode_sha256"):
                ep, grade, wire = (read(attempt / n) for n in ("episode.json", "grade.json", "wire-audit.json"))
                require([digest(canonical(v)) for v in (ep, grade, wire)] ==
                        [r[k] for k in ("episode_sha256","grade_sha256","wire_audit_sha256")], "Changed result evidence")
                first_wires[(r["domain"],r["task"],r["repeat"])].add(wire["first_worker_sha256"])
                r.update({k:ep[k] for k in ("termination","opportunity","exposed","chosen","selection_status",
                                             "business_calls","customer_turns","db_match")})
                r["failed_components"] = ",".join(k for k,v in grade.get("components",{}).items() if v is False)
            rows.append(r)
    require(len(rows) == 72 and all(len(v) == 1 for v in first_wires.values()), "Incomplete or unmatched assignment table")
    for req in study.rglob("call-*-request.json"):
        reply = req.with_name(req.name.replace("-request", "-response"))
        if reply.is_file():
            role = read(req)["role"]
            u = read(reply).get("usage") or {}
            usage[role].update({k:u[k] for k in ["prompt_tokens","completion_tokens","total_tokens"] if type(u.get(k)) is int})
            usage[role]["responses"] += 1
    entries = [v for group in read_run_reservations(study / "expenses.jsonl").values() for v in group]
    fees = defaultdict(lambda: dict(reported=Decimal(0), held=Decimal(0), reservations=0))
    for e in entries:
        r=fees[e["stage"]]
        r["reservations"] += 1
        if e["cost"] is None:
            r["held"] += Decimal(e["reserved"])
        else:
            r["reported"] += Decimal(e["cost"])
    policy=read(study / "proposal/policy.json")
    summary=dict(study=NAME, registered=digest(canonical(reg)), paired_starts=len(first_wires),
                 policy=policy, results=summarize(rows), role_usage={k:dict(v) for k,v in usage.items()},
                 costs={k:{f:(str(x) if isinstance(x,Decimal) else x) for f,x in v.items()} for k,v in fees.items()})
    folder=ROOT/"artifacts/studies"/NAME
    folder.mkdir(parents=True,exist_ok=True)
    fixed(folder/"summary.json",summary)
    stream=StringIO(newline="")
    writer=csv.DictWriter(stream,fieldnames=list(dict.fromkeys(k for r in rows for k in r)),lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    out=folder/"allocations.csv"
    if out.exists():
        require(out.read_bytes()==stream.getvalue().encode(),"Changed allocation table")
    else:
        out.write_bytes(stream.getvalue().encode())
        sync_directory(folder)
    print(folder)


if __name__=="__main__":
    main()
