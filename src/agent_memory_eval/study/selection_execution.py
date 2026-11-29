"""Durable request records and one shared spend ceiling for new-customer selection."""
from copy import deepcopy
from pathlib import Path
import time

from agent_memory_eval.analysis.recorded_decisions import require
from agent_memory_eval.contracts.core import canonical, digest
from agent_memory_eval.experiments.forms_batch import endpoint_terms
from agent_memory_eval.models import ProviderError
from agent_memory_eval.models.openrouter import OpenRouterClient
from agent_memory_eval.study.adapters.tau_banking import study_models
from agent_memory_eval.study.lookup_execution import ConcurrentExpenses
from agent_memory_eval.study.records import fixed, read


def resolve(root):
    profile = read(root / "protocols/models/project-standard-v1.json")
    conn_file = root / profile["connection"]["path"]
    require(digest(conn_file.read_bytes()) == profile["connection"]["sha256"], "Changed model profile connection")
    conn = read(conn_file)
    models, models_judge = study_models(dict(expected_endpoint_terms=profile["endpoint_terms"], judge=profile["judge"]), conn)
    models["grader"] = models_judge
    require(endpoint_terms(models) == profile["endpoint_terms"] and
            {k: m["canonical_slug"] for k, m in models.items()} == profile["expected_revisions"],
            "Expected registered endpoints, revisions and prices")
    require(all("seed" in models[r]["selected_endpoint"]["supported_parameters"] for r in ("worker", "grader")),
            "Assigned worker or grader seed unsupported")
    settings = {k: conn[k] for k in ("worker", "user_simulator")}
    settings["grader"] = dict(provider=profile["judge"]["route"], parameters=profile["judge"]["parameters"])
    return models, settings


def transient(code):
    return code == "TRANSPORT_UNKNOWN" or code == "HTTP_429" or (
        code.startswith("HTTP_5") and len(code) == 8 and code[-3:].isdigit())


class RecordedCall:
    """One call stream per role-isolated session, including resumable graded evidence."""

    def __init__(self, study, folder, models, settings, banks, seed, admission):
        self.folder = folder
        self.models = models
        self.settings = settings
        self.banks = banks
        self.seed = seed
        self.guard = ConcurrentExpenses(study, 3)
        self.guard.admission = admission
        self.guard.run_id = str(folder.relative_to(study))
        self.number = 0

    def __call__(self, role, messages, *, tools=None, seed=None, max_tokens=None):
        base = {"proposer": "worker", "selector": "worker"}.get(role, role)
        model, config = self.models[base], self.settings[base]
        params = deepcopy(config["parameters"])
        if base != "user_simulator":
            params["seed"] = self.seed if seed is None else seed
        if max_tokens is not None:
            cap = "max_tokens" if "max_tokens" in params else "max_completion_tokens"
            params[cap] = max_tokens
        wire = dict(params, messages=messages, model=model["id"], provider=config["provider"], stream=False)
        if role in {"proposer", "selector", "grader"}:
            require("response_format" in model["selected_endpoint"]["supported_parameters"], "JSON output unsupported")
            wire["response_format"] = {"type": "json_object"}
        if tools:
            wire.update(tools=tools, tool_choice="auto")
        if role == "proposer":
            # A spoken quotation remains public; internal full records must never cross roles.
            encoded_messages = [str(m.get("content", "")) for m in messages]
            require(not any(item["body"] in text for item in self.banks for text in encoded_messages),
                    f"Candidate body entered {role} input")
        self.number += 1
        prefix = f"call-{self.number:04d}"
        req = self.folder / (prefix + "-request.json")
        out = self.folder / (prefix + "-response.json")
        err = self.folder / (prefix + "-error.json")
        draft = dict(role=role, wire=wire, sha256=digest(canonical(wire)))
        if req.exists():
            require(read(req) == draft, "Resume would change a submitted input")
            if out.exists():
                return read(out)
            if err.exists():
                raise ProviderError(read(err)["code"])
            raise RuntimeError("Unreconciled submitted request at " + str(req))
        fixed(req, draft)
        self.guard.stage = role
        client = OpenRouterClient(model, self.guard, route=config["provider"], max_input_bytes=650000,
                                  timeout_seconds=120)
        try:
            response = client.respond(wire)
        except ProviderError as exc:
            code = exc.code
            if code == "PROVIDER_RESPONSE_ERROR" and isinstance(exc.response, dict):
                api_code = exc.response.get("error", {}).get("code")
                if type(api_code) is int:
                    code = "HTTP_" + str(api_code)
            fixed(err, dict(code=code, submitted=exc.submitted, at=time.time()))
            raise ProviderError(code) from None
        require(response.get("provider") == model["selected_endpoint"]["provider_name"] and
                response.get("model") in {model["id"], model["canonical_slug"]}, "Unregistered provider response")
        fixed(out, response)
        return response


def wire_audit(directory, candidates, case, arm, result):
    """Read what was submitted, including the customer and judge input, independently of episode counters."""
    first = None
    exposures = []
    roles = {}
    selection = result["selection_evidence"]
    selector_calls = iter(selection["attempts"])
    requests = iter(result["request_evidence"])
    for req in sorted(directory.glob("call-*-request.json")):
        r = read(req)
        role, wire = r["role"], r["wire"]
        require(digest(canonical(wire)) == r["sha256"], "Changed wire record")
        roles[role] = roles.get(role, 0) + 1
        content = [str(m.get("content", "")) for m in wire["messages"]]
        seen = [item["task"] for item in candidates if any(item["body"] in text for text in content)]
        if role in {"worker", "user_simulator"}:
            tracked = next(requests)
            require(tracked["role"] == role and tracked["messages_sha256"] == digest(canonical(wire["messages"])),
                    "Wire messages differ from native role projection")
        if role == "worker":
            if first is None:
                require(not seen and any(m.get("role") == "user" and m.get("content") == case["opening"]
                                         for m in wire["messages"]), "Unexpected starting worker input")
                first = r["sha256"]
            if tracked["memory_index"] is not None:
                injected = wire["messages"][tracked["memory_index"]]
                require(digest(canonical(injected)) == result["selection_evidence"]["memory_message_sha256"] and seen,
                        "Missing selected memory in native wire")
                exposures.append(dict(request=req.name, sources=seen))
        elif role == "user_simulator":
            public = [result["transcript"][i] for i in tracked["public_dialogue_indices"]]
            expected = [dict(role="assistant" if m["role"] == "user" else "user", content=m["content"]) for m in public]
            require(wire["messages"][1:] == expected and not any(
                item["body"] in str(wire["messages"][0].get("content","")) for item in candidates),
                "Customer messages contain non-public inputs")
        elif role == "selector":
            lookup, = [a for a in result["actions"] if a["tool_result_index"] == selection["opportunity_result_index"]]
            history = result["transcript"][:lookup["tool_result_index"] + 1]
            items = {c["task"]: c["title"] for c in candidates}
            packet = dict(conversation=[m for m in history if m["role"] in {"user", "assistant"} and not m.get("tool_calls")],
                          verified_tool_result={k: lookup[k] for k in ("name", "arguments", "result")},
                          titles=[dict(number=i, title=items[t]) for i,t in enumerate(selection["candidate_order"],1)])
            require(len(wire["messages"]) == 2 and wire["messages"][1]["content"] == canonical(packet).decode()
                    and next(selector_calls)["messages_sha256"] == digest(canonical(wire["messages"])),
                    "Selector input differs from the public dialogue, verified return and three titles")
        elif role == "grader":
            from agent_memory_eval.study.selection_grade import _project
            packet, _ = _project(result)
            require(len(wire["messages"]) == 2 and wire["messages"][1]["content"] == canonical(packet).decode(),
                    "Grader received evidence outside the blind dialogue")
    require(next(requests, None) is None and next(selector_calls, None) is None, "Missing recorded role wire")
    selected = result.get("chosen")
    require(first and bool(exposures) == result["exposed"] and
            all(e["sources"] == [selected] for e in exposures) and
            (arm != "none" or not exposures) and (arm == "select" or not roles.get("selector")),
            "Registered assignment and actual memory exposure differ")
    return dict(first_worker_sha256=first, exposures=exposures, requests=roles)
