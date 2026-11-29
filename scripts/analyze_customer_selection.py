"""Rebuild the 72 assigned results and paired contrasts from sealed records without model calls."""
from collections import Counter, defaultdict
import csv
from decimal import Decimal
from io import StringIO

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
                             chosen=dict(Counter(r["domain"] + "/" + str(r["chosen"]) for r in observed if r["chosen"] is not None)),
                             selected_recent=sum(r["chosen"] == r["recent_id"] for r in observed if r["exposed"]),
                             business_calls=sum(r["business_calls"] for r in observed),
                             customer_turns=sum(r["customer_turns"] for r in observed),
                             tokens=sum(r["tokens_all_attempts"] for r in samples),
                             selector_tokens=sum(r["selector_tokens"] for r in samples),
                             reported_usd=str(sum(Decimal(r["reported_usd"]) for r in samples)),
                             held_usd=str(sum(Decimal(r["held_usd"]) for r in samples)))
        result[name] = dict(arms=arms, differences={a+"-"+b:paired(group,a,b) for a,b in
                                                    [("select","recent"),("select","none"),("recent","none")]})
    return result


def main():
    study = ROOT / "runs" / NAME
    reg = read(study / "registration.json")
    protocol = ROOT / "protocols/diagnostics" / (NAME + ".json")
    require(digest(protocol.read_bytes()) == reg["protocol_sha256"], "Changed evaluation roster")
    benchmarks = read(protocol)["benchmarks"]
    cases = {(d, c["object_id"]): c for d, part in benchmarks.items() for c in part["evaluation_only"]}
    rows = []
    evidence = {}
    mechanisms = []
    first_wires = defaultdict(set)
    usage = defaultdict(Counter)
    slot_usage = defaultdict(Counter)
    for block in reg["slots"]:
        for arm in block["arms"]:
            path = study / block["domain"] / block["task"] / str(block["repeat"]) / arm
            r = read(path / "result.json")
            require((r["domain"], r["task"], r["repeat"], r["arm"]) ==
                    (block["domain"], block["task"], block["repeat"], arm), "Slot identity mismatch")
            r["current_state"] = cases[(r["domain"], r["task"])]["current_state"]
            r["recent_id"] = benchmarks[r["domain"]]["candidates_recent_first"][0]["task"]
            attempt = path / f"attempt-{r['attempt']}"
            if r.get("episode_sha256"):
                ep, grade, wire = (read(attempt / n) for n in ("episode.json", "grade.json", "wire-audit.json"))
                require([digest(canonical(v)) for v in (ep, grade, wire)] ==
                        [r[k] for k in ("episode_sha256","grade_sha256","wire_audit_sha256")], "Changed result evidence")
                require(r["correct"] is grade["correct"] and (r["correct"] is None or type(r["correct"]) is bool),
                        "Allocation and sealed grade differ")
                first_wires[(r["domain"],r["task"],r["repeat"])].add((arm,wire["first_worker_sha256"]))
                r.update({k:ep[k] for k in ("termination","opportunity","exposed","chosen","selection_status",
                                             "business_calls","customer_turns","db_match")})
                r["failed_components"] = ",".join(k for k,v in grade.get("components",{}).items() if v is False)
                evidence[(r["domain"],r["task"],r["repeat"],arm)] = dict(
                    arm=arm, correct=r["correct"], chosen=ep["chosen"], state_match=ep["db_match"],
                    failed_components=r["failed_components"], cited_utterances=grade.get("evidence", {}).get("utterances"),
                    calls=[dict(name=a["name"],success=a["success"]) for a in ep["actions"]
                           if a.get("change_or_transfer")],
                    first_exposure=ep["selection_evidence"].get("first_exposure_request"),
                    episode_sha256=r["episode_sha256"], grade_sha256=r["grade_sha256"])
                changes = [a for a in ep["actions"] if a["change_or_transfer"]]
                first = changes[0] if changes else None
                source_order = ep["selection_evidence"]["candidate_order"]
                mechanisms.append(dict(domain=r["domain"], task=r["task"], repeat=r["repeat"], arm=arm,
                    selected_position=(source_order.index(ep["chosen"])+1 if ep["chosen"] is not None else None),
                    first_change=(dict(name=first["name"], arguments=first["arguments"], success=first["success"])
                                  if first else None),
                    customer_turns_after_opening_before_first_change=(
                        sum(m["role"]=="user" for m in ep["transcript"][1:first["message_index"]]) if first else None)))
            rows.append(r)
    require(len(rows) == 72 and all(len({wire for arm,wire in block}) == 1 for block in first_wires.values()), "Incomplete or unmatched assignment table")
    for req in study.rglob("call-*-request.json"):
        reply = req.with_name(req.name.replace("-request", "-response"))
        if reply.is_file():
            role = read(req)["role"]
            u = read(reply).get("usage") or {}
            usage[role].update({k:u[k] for k in ["prompt_tokens","completion_tokens","total_tokens"] if type(u.get(k)) is int})
            usage[role]["responses"] += 1
            if len(req.relative_to(study).parts) == 6:
                slot = req.relative_to(study).parts[:4]
                slot_usage[slot][role] += u.get("total_tokens") or 0
    entries = [v for group in read_run_reservations(study / "expenses.jsonl").values() for v in group]
    fees = defaultdict(lambda: dict(reported=Decimal(0), held=Decimal(0), reservations=0))
    slot_fees = defaultdict(lambda: [Decimal(0), Decimal(0)])
    for e in entries:
        parts = e["run"].split("/")
        if len(parts) == 5:
            amounts = slot_fees[tuple(parts[:4])]
            if e["cost"] is None:
                amounts[1] += Decimal(e["reserved"])
            else:
                amounts[0] += Decimal(e["cost"])
        r=fees[e["stage"]]
        r["reservations"] += 1
        if e["cost"] is None:
            r["held"] += Decimal(e["reserved"])
        else:
            r["reported"] += Decimal(e["cost"])
    for row in rows:
        slot = (row["domain"], row["task"], str(row["repeat"]), row["arm"])
        tokens = slot_usage[slot]
        spent, held = slot_fees[slot]
        row.update(tokens_all_attempts=sum(tokens.values()), selector_tokens=tokens["selector"],
                   reported_usd=str(spent), held_usd=str(held))
    policy=read(study / "proposal/policy.json")
    summary=dict(study=NAME, registered=digest(canonical(reg)), paired_starts=sum(len(v)==3 for v in first_wires.values()),
                 policy=policy, results=summarize(rows), role_usage={k:dict(v) for k,v in usage.items()},
                 costs={k:{f:(str(x) if isinstance(x,Decimal) else x) for f,x in v.items()} for k,v in fees.items()})
    folder=ROOT/"artifacts/studies"/NAME
    folder.mkdir(parents=True,exist_ok=True)
    fixed(folder/"summary.json",summary)
    discordant=[]
    for b in reg["slots"]:
        key=(b["domain"],b["task"],b["repeat"])
        selected=evidence.get((*key, "select"))
        recent=evidence.get((*key, "recent"))
        if selected and recent and {selected["correct"], recent["correct"]}=={True,False}:
            discordant.append(dict(domain=key[0], task=key[1], repeat=key[2], select=selected, recent=recent,
                                   none=evidence.get((*key,"none"))))
    fixed(folder/"discordant-primary.json",discordant)
    fixed(folder/"mechanisms.json",mechanisms)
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
