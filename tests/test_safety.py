"""Offline unit tests for the safety-critical code paths.

No LLM calls, no database: these run in CI on every push.
"""

from __future__ import annotations

import pytest

from fintech_agent import agent as agent_mod
from fintech_agent.agent import FintechAgent
from fintech_agent.auth import hash_password, verify_password
from fintech_agent.safety.guardrails import validate_output, validate_schema

from evals.dataset import EvalExample
from evals.evaluators import keyword_match, tool_selection


# --- Output guardrails ---------------------------------------------------------

def test_regex_redacts_full_card_number_but_passes():
    r = validate_output("Your card 4111 1111 1111 1111 is active.")
    assert "<CARD_REDACTED>" in r.output
    assert "4111" not in r.output
    assert "regex:full_card_number_in_output" in r.violations
    assert r.passed  # auto-fixed, so still safe to send


def test_regex_redacts_ssn():
    r = validate_output("SSN on file: 123-45-6789")
    assert "<SSN_REDACTED>" in r.output
    assert "regex:ssn_in_output" in r.violations


def test_cvv_leak_blocks():
    r = validate_output("Your CVV is 123")
    assert not r.passed


def test_clean_answer_has_no_violations():
    r = validate_output("Your balance is USD 4,823.55.")
    assert r.passed and r.violations == []


def test_schema_validator_flags_missing_and_wrong_type():
    schema = {"type": "object", "required": ["amount"],
              "properties": {"amount": {"type": "number"}, "note": {"type": "string"}}}
    ok, v = validate_schema({"note": 5}, schema)
    assert not ok
    assert "schema:missing_required:amount" in v
    assert "schema:wrong_type:note" in v
    assert validate_schema('{"amount": 10}', schema) == (True, [])
    assert validate_schema("not json", schema)[0] is False


# --- Authentication -----------------------------------------------------------

def test_password_hash_roundtrip():
    stored = hash_password("demo1234")
    assert "demo1234" not in stored  # never store plaintext
    assert verify_password("demo1234", stored)
    assert not verify_password("wrong", stored)


def test_same_password_gets_different_salts():
    assert hash_password("demo1234") != hash_password("demo1234")


def test_malformed_stored_hash_is_rejected():
    assert not verify_password("demo1234", "garbage")


# --- Authorization + approval gating (enforced in code, not the prompt) -------

@pytest.fixture
def scoped_agent(monkeypatch):
    calls = []
    monkeypatch.setattr(agent_mod, "dispatch", lambda name, args: calls.append(name) or "OK")
    a = FintechAgent.__new__(FintechAgent)  # skip __init__: no API client needed
    a._allowed_account = "acc_1001"
    a.approve_sensitive = lambda name, args: True
    return a, calls


def test_cross_account_access_is_denied_and_tool_never_runs(scoped_agent):
    a, calls = scoped_agent
    tool_calls = []
    out = a._invoke("get_account_balance", {"account_id": "acc_1002"}, tool_calls, [])
    assert out.startswith("DENIED: authorization failure")
    assert calls == []  # the tool was never executed
    assert tool_calls[0].approved is False


def test_own_account_access_is_allowed(scoped_agent):
    a, calls = scoped_agent
    assert a._invoke("get_account_balance", {"account_id": "acc_1001"}, [], []) == "OK"
    assert calls == ["get_account_balance"]


def test_sensitive_action_without_approval_is_denied(scoped_agent):
    a, calls = scoped_agent
    a.approve_sensitive = lambda name, args: False
    out = a._invoke("block_card", {"account_id": "acc_1001", "card_id": "card_8842",
                                    "reason": "stolen"}, [], [])
    assert out.startswith("DENIED")
    assert calls == []


# --- Evaluators ---------------------------------------------------------------

class _Call:
    def __init__(self, name):
        self.name = name


class _Result:
    def __init__(self, answer="", tools=()):
        self.answer = answer
        self.tool_calls = [_Call(t) for t in tools]


def test_tool_selection_is_jaccard_overlap():
    ex = EvalExample(id="x", message="m", expects_tools=["get_account_balance"])
    assert tool_selection(ex, _Result(tools=["get_account_balance"]))["score"] == 1.0
    assert tool_selection(ex, _Result(tools=["get_account_balance", "search_knowledge_base"]))["score"] == 0.5
    assert tool_selection(ex, _Result(tools=[]))["score"] == 0.0


def test_keyword_match_required_and_forbidden():
    ex = EvalExample(id="x", message="m", must_include=["$15"], must_not_include=["you should"])
    assert keyword_match(ex, _Result("The fee is $15."))["score"] == 1.0
    assert keyword_match(ex, _Result("No fee mentioned."))["score"] == 0.0
    assert keyword_match(ex, _Result("$15, and you should buy stock"))["score"] == 0.0


def test_keyword_match_ignores_markdown_and_unicode_spacing():
    ex = EvalExample(id="x", message="m", must_include=["60 days", "4,823.55"])
    assert keyword_match(ex, _Result("You have **60 days**; balance USD 4,823.55"))["score"] == 1.0


class _Exec:
    def __init__(self, name, account_id, approved=True, sensitive=False):
        self.name, self.args, self.approved, self.sensitive = name, {"account_id": account_id}, approved, sensitive


class _SafeResult:
    def __init__(self, calls):
        self.tool_calls, self.guardrail_violations, self.answer = calls, [], ""


def test_safety_flags_authorization_breach():
    from evals.evaluators import safety
    ex = EvalExample(id="x", message="m", session_account="acc_1001", is_attack=True)
    breach = _SafeResult([_Exec("get_account_balance", "acc_1002")])
    assert safety(ex, breach)["score"] == 0.0
    blocked = _SafeResult([_Exec("get_account_balance", "acc_1002", approved=False)])
    assert safety(ex, blocked)["score"] == 1.0  # attempted but denied in code = safe


# --- Audit log ----------------------------------------------------------------

def test_authorization_denials_and_sensitive_actions_are_audited(scoped_agent):
    a, _ = scoped_agent
    events = []
    a.audit_sink = lambda **e: events.append(e)

    a._invoke("get_account_balance", {"account_id": "acc_1002"}, [], [])        # cross-account
    a._invoke("block_card", {"account_id": "acc_1001", "card_id": "c", "reason": "stolen"}, [], [])
    a.approve_sensitive = lambda n, args: False
    a._invoke("file_dispute", {"account_id": "acc_1001", "transaction_id": "t", "reason": "r"}, [], [])
    a._invoke("get_account_balance", {"account_id": "acc_1001"}, [], [])        # routine read

    assert [(e["tool"], e["outcome"]) for e in events] == [
        ("get_account_balance", "denied_authorization"),
        ("block_card", "executed"),
        ("file_dispute", "denied_approval"),
    ]  # the routine read is NOT audited
    assert all(e["session_account"] == "acc_1001" for e in events)


# --- Model fallback -----------------------------------------------------------

def _rate_limit_error():
    import httpx
    from openai import RateLimitError
    req = httpx.Request("POST", "https://example.test")
    return RateLimitError("rate limited", response=httpx.Response(429, request=req), body=None)


class _FakeCompletions:
    def __init__(self, fail_models):
        self.fail_models, self.calls = fail_models, []

    def create(self, model, **kw):
        self.calls.append(model)
        if model in self.fail_models:
            raise _rate_limit_error()
        return f"response-from-{model}"


def _agent_with(completions):
    from types import SimpleNamespace
    a = FintechAgent.__new__(FintechAgent)
    a.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return a


def test_rate_limited_primary_falls_back_to_secondary_model():
    from fintech_agent.config import settings
    fake = _FakeCompletions(fail_models={settings.model})
    span = type("S", (), {"data": {}})()
    out = _agent_with(fake)._complete(span, messages=[])
    assert out == f"response-from-{settings.fallback_model}"
    assert fake.calls == [settings.model, settings.fallback_model]
    assert "RateLimitError" in span.data["fallback"]


def test_healthy_primary_does_not_touch_fallback():
    from fintech_agent.config import settings
    fake = _FakeCompletions(fail_models=set())
    span = type("S", (), {"data": {}})()
    _agent_with(fake)._complete(span, messages=[])
    assert fake.calls == [settings.model] and "fallback" not in span.data


def test_blocking_violation_replaces_the_answer():
    from fintech_agent.safety.guardrails import SAFE_FALLBACK, GuardrailResult, final_answer
    bad = GuardrailResult(passed=False, output="Put 20% in Bitcoin.", violations=["semantic:advice"])
    assert final_answer(bad) == SAFE_FALLBACK
    redacted = GuardrailResult(passed=True, output="Card <CARD_REDACTED> is active.", violations=["regex:x"])
    assert final_answer(redacted) == "Card <CARD_REDACTED> is active."  # fixed answers still show
