"""최종 발표 가이드에 쓴 파생 수치를 원자료에서 다시 계산한다.

대상 문서: docs/presentations/20261206-final-talk-guide.md
실행: uv run python artifacts/presentations/20261206-final-talk-guide/analyze.py
결과: 같은 폴더의 numbers.json (표준 라이브러리만 사용)
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
FIVE = ROOT / "artifacts/studies/retail-airline-five-forms-01"
BFCL = ROOT / "artifacts/studies/bfcl-five-forms-256-01"
OWN = ROOT / "artifacts/studies/own-mixed-readers-final-01"
ARMS = ("fact", "episode", "procedure", "lesson", "free", "select")
INPUTS = (
    FIVE / "reader-allocations.csv",
    FIVE / "candidate-relevance.csv",
    FIVE / "free-vs-select-pairs.csv",
    BFCL / "allocations.csv",
    BFCL / "memories.csv",
    OWN / "reader-allocations.csv",
)
# 기억이 '호출하지 말라'는 취지를 직접 적었는지 거칠게 세는 키워드 패턴
DO_NOT_CALL = re.compile(
    r"(should not|shouldn't|do not call|don't call|avoid calling|no (?:function|tool) call"
    r"|not (?:have )?call|unnecessar|irrelevan|without calling|not appropriate|no suitable"
    r"|not applicable|none of the (?:available )?functions|refrain|abstain)",
    re.I,
)


def read(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def outcome(row: dict[str, str]) -> bool | None:
    """등록 결과를 쓰고, 등록 결과가 없으면 인증된 기술 보충 결과를 쓴다."""
    value = row["official_success"] or row["supplement_success"]
    return {"True": True, "False": False}.get(value)


def five_forms() -> dict:
    rows = read(FIVE / "reader-allocations.csv")
    result: dict = {}
    for bench in ("retail", "airline"):
        arms = {}
        for arm in ARMS:
            rs = [r for r in rows if r["benchmark"] == bench and r["arm"] == arm]
            graded = [r for r in rs if outcome(r) is not None]
            kept = [r for r in rs if r["source_success"] == "True"]
            lost = [r for r in kept if r["transition"] == "success_to_failure"]
            effort = [
                r
                for r in rs
                if all(r[k] for k in ("reader_tokens", "r1_tokens", "reader_business_calls", "r1_business_calls"))
            ]
            calls_1 = sum(float(r["r1_business_calls"]) for r in effort)
            calls_2 = sum(float(r["reader_business_calls"]) for r in effort)
            tokens_1 = sum(float(r["r1_tokens"]) for r in effort)
            tokens_2 = sum(float(r["reader_tokens"]) for r in effort)
            arms[arm] = {
                "success": sum(outcome(r) is True for r in graded),
                "graded": len(graded),
                "registered_transitions": dict(Counter(r["transition"] for r in rs)),
                "first_pass_successes": len(kept),
                "success_to_failure": len(lost),
                "success_to_failure_first_decision_transfer": sum(
                    r["decision_call"] == "transfer_to_human_agents" for r in lost
                ),
                "effort_pairs": len(effort),
                "business_calls_first_pass": int(calls_1),
                "business_calls_second_pass": int(calls_2),
                "business_calls_change_pct": round(100 * (calls_2 / calls_1 - 1), 1),
                "total_tokens_change_pct": round(100 * (tokens_2 / tokens_1 - 1), 1),
            }
        result[bench] = arms
    by_task = {(r["task"], r["arm"]): outcome(r) for r in rows if r["benchmark"] == "retail"}
    tasks = {task for task, _ in by_task}
    lesson_only = sum(by_task.get((t, "lesson")) is True and by_task.get((t, "fact")) is False for t in tasks)
    fact_only = sum(by_task.get((t, "lesson")) is False and by_task.get((t, "fact")) is True for t in tasks)
    discordant = lesson_only + fact_only
    tail = sum(math.comb(discordant, i) for i in range(min(lesson_only, fact_only) + 1)) / 2**discordant
    result["retail_lesson_vs_fact"] = {
        "lesson_only_success": lesson_only,
        "fact_only_success": fact_only,
        "exact_sign_test_two_sided_p": round(min(1.0, 2 * tail), 4),
    }
    return result


def candidate_relevance() -> dict:
    rows = read(FIVE / "candidate-relevance.csv")
    groups: dict = defaultdict(list)
    for row in rows:
        groups[(row["benchmark"], row["task"])].append(row)
    result = {}
    for bench in ("retail", "airline"):
        keys = [k for k in groups if k[0] == bench]
        eligible = [
            k
            for k in keys
            if all(c["label"] in ("relevant", "unrelated") for c in groups[k])
            and any(c["label"] == "relevant" for c in groups[k])
        ]
        others = [c for k in keys for c in groups[k] if c["own"] == "False"]
        result[bench] = {
            "eligible_tasks": len(eligible),
            "own_candidate_relevant": sum(
                any(c["own"] == "True" and c["label"] == "relevant" for c in groups[k]) for k in eligible
            ),
            "other_candidates": len(others),
            "other_candidates_relevant": sum(c["label"] == "relevant" for c in others),
            "other_candidates_relevant_in_eligible_lists": sum(
                c["own"] == "False" and c["label"] == "relevant" for k in eligible for c in groups[k]
            ),
        }
    return result


def select_cost() -> dict:
    rows = read(FIVE / "free-vs-select-pairs.csv")
    result = {}
    for bench in ("retail", "airline"):
        rs = [r for r in rows if r["benchmark"] == bench and r["select_tokens"] and r["auto_tokens"]]
        result[bench] = {
            "pairs": len(rs),
            "median_token_difference": statistics.median(float(r["select_tokens"]) - float(r["auto_tokens"]) for r in rs),
            "median_request_difference": statistics.median(
                float(r["select_requests"]) - float(r["auto_requests"]) for r in rs
            ),
        }
    return result


def no_memory_reruns() -> dict:
    """자기·혼합 실험의 조회 조건 중 본문을 한 번도 읽지 않은 상담을 기억 없는 재수행으로 쓴다."""
    rows = read(OWN / "reader-allocations.csv")
    lookup = [r for r in rows if r["reading_policy"] != "preload" and r["success"] in ("True", "False")]
    result: dict = {
        "graded_lookup_sessions": len(lookup),
        "graded_lookup_sessions_with_body_in_input": sum(
            r["own_body_items_in_input"] not in ("", "0") or r["other_body_items_in_input"] not in ("", "0")
            for r in lookup
        ),
        "benchmarks": {},
    }
    for bench in ("retail", "airline", "bfcl"):
        rs = [r for r in lookup if r["benchmark"] == bench]
        per_task: dict = defaultdict(list)
        per_condition: dict = defaultdict(list)
        for row in rs:
            per_task[row["task"]].append(row["success"] == "True")
            per_condition[row["condition"]].append(row["success"] == "True")
        first = {
            r["task"]: r["first_pass_success"] == "True"
            for r in rows
            if r["benchmark"] == bench and r["first_pass_success"] in ("True", "False")
        }
        rate = {task: sum(v) / len(v) for task, v in per_task.items()}
        condition_pct = sorted(100 * sum(v) / len(v) for v in per_condition.values())
        entry = {
            "tasks": len(rate),
            "sessions": len(rs),
            "conditions": len(condition_pct),
            "condition_success_pct_min": round(condition_pct[0], 1),
            "condition_success_pct_max": round(condition_pct[-1], 1),
            "first_pass_successes": sum(first.get(t) is True for t in rate),
            "first_pass_failures": sum(first.get(t) is False for t in rate),
            "expected_successes": round(sum(rate.values()), 1),
            "expected_success_to_success": round(sum(v for t, v in rate.items() if first.get(t) is True), 1),
            "expected_failure_to_success": round(sum(v for t, v in rate.items() if first.get(t) is False), 1),
        }
        if bench == "bfcl":
            no_call = {r["task"] for r in rs if r["bfcl_expected_call"] == "False"}
            entry["no_call_tasks"] = len(no_call)
            entry["expected_no_call_successes"] = round(sum(rate[t] for t in no_call), 1)
        result["benchmarks"][bench] = entry
    return result


def bfcl_failure_memos() -> dict:
    allocations = read(BFCL / "allocations.csv")
    memories = {(r["task"], r["form"]): r for r in read(BFCL / "memories.csv")}
    after_failure = [r for r in allocations if r["arm"] == "lesson" and r["baseline"] == "False"]
    repeated = [r for r in after_failure if r["success"] == "False" and r["business_calls"] not in ("", "0")]
    recovered = [r for r in after_failure if r["success"] == "True"]

    def says_do_not_call(rs: list[dict[str, str]]) -> int:
        texts = (memories[(r["task"], "lesson")] for r in rs)
        return sum(bool(DO_NOT_CALL.search(m["title"] + " " + m["body"])) for m in texts)

    return {
        "lesson_after_first_pass_failure": len(after_failure),
        "repeated_unnecessary_call": len(repeated),
        "recovered": len(recovered),
        "memo_says_do_not_call_among_repeated": says_do_not_call(repeated),
        "memo_says_do_not_call_among_recovered": says_do_not_call(recovered),
        "example_irrelevance_101_lesson_title": memories[("irrelevance_101", "lesson")]["title"],
        "example_irrelevance_101_repeated": any(r["task"] == "irrelevance_101" for r in repeated),
    }


def main() -> None:
    numbers = {
        "inputs_sha256": {
            str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in INPUTS
        },
        "five_forms": five_forms(),
        "candidate_relevance": candidate_relevance(),
        "select_cost": select_cost(),
        "no_memory_reruns": no_memory_reruns(),
        "bfcl_failure_memos": bfcl_failure_memos(),
    }
    out = HERE / "numbers.json"
    out.write_text(json.dumps(numbers, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(out.relative_to(ROOT))


if __name__ == "__main__":
    main()
