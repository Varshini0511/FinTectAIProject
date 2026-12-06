"""Execute one eval example against the real agent.

Shared by every runner (local table, LangSmith experiment) so a test case means
the same thing everywhere. Handles the two richer case types:

  - multi-turn: `followups` are sent after `message`, carrying conversation
    memory, and the FINAL turn's result is what gets scored;
  - authenticated: `session_account` scopes the run to one customer's account,
    exactly as a logged-in UI session would.
"""

from __future__ import annotations

from fintech_agent import AgentResult, FintechAgent

from .dataset import EvalExample


def run_example(agent: FintechAgent, ex: EvalExample) -> AgentResult:
    history: list[dict] = []
    result: AgentResult | None = None
    for turn in [ex.message, *ex.followups]:
        result = agent.run(turn, history=history, allowed_account_id=ex.session_account)
        history.append({"role": "user", "content": result.user_message})
        history.append({"role": "assistant", "content": result.answer})
    return result
