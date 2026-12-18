"""The usage report lists paid calls refused before settle, by caller."""
import importlib.util
import pathlib

_spec = importlib.util.spec_from_file_location(
    "agentpay_usage", pathlib.Path(__file__).parent.parent / "tools" / "agentpay_usage.py")
usage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(usage)


def _row(ua, tool="session_create", reason="refused_before_settle: missing_required_parameters",
         state="rejected", at="2026-12-18T09:50:00", addr=None):
    return {"user_agent": ua, "tool_name": tool, "error_reason": reason,
            "state": state, "created_at": at, "agent_address": addr}


def test_groups_by_caller_tool_and_reason():
    rows = [_row("router/0.1", at="2026-12-17T09:50:00"),
            _row("router/0.1", at="2026-12-18T09:50:00"),
            _row("buyer/2", tool="pre_trade_check",
                 reason="refused_before_settle: invalid_parameters")]
    assert usage.refused_before_settle(rows) == [
        ("router/0.1", "session_create", "missing_required_parameters", 2, "2026-12-18T09:50"),
        ("buyer/2", "pre_trade_check", "invalid_parameters", 1, "2026-12-18T09:50"),
    ]


def test_other_rejections_and_settled_rows_are_left_out():
    rows = [_row("x/1", reason="NotEnoughFunds"),
            _row("x/1", state="payment_done", reason=None),
            _row("x/1", reason=None)]
    assert usage.refused_before_settle(rows) == []


def test_our_own_test_calls_are_left_out():
    assert usage.refused_before_settle([_row("agentpay-review/1.0")]) == []
