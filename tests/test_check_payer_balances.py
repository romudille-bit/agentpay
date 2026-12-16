"""tools/check_payer_balances.py: exit codes and the wallet list."""
import importlib.util
import pathlib

import pytest

_PATH = pathlib.Path(__file__).resolve().parents[1] / "tools" / "check_payer_balances.py"
_spec = importlib.util.spec_from_file_location("check_payer_balances", _PATH)
cpb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cpb)

WALLETS = [
    ("analyst", "stacks", "SP000", "sBTC", 0.50),
    ("prober", "base", "0x" + "c5" * 20, "USDC", 1.00),
    ("analyst", "stellar", "GAAA", "XLM", None),
]


@pytest.fixture
def run(monkeypatch, capsys):
    def _run(values, argv=()):
        def read(chain, address, asset):
            v = values[(chain, asset)]
            if isinstance(v, Exception):
                raise v
            return v, f"{v} {asset}"
        monkeypatch.setattr(cpb, "load_wallets", lambda: WALLETS)
        monkeypatch.setattr(cpb, "read", read)
        monkeypatch.setattr(cpb.sys, "argv", ["check_payer_balances.py", *argv])
        return cpb.main(), capsys.readouterr().out
    return _run


def test_all_above_floor_exits_0(run):
    code, out = run({("stacks", "sBTC"): 0.9, ("base", "USDC"): 5.0, ("stellar", "XLM"): 0.0})
    assert code == 0 and "3/3 ok, 0 low, 0 unread" in out


def test_a_wallet_below_its_floor_exits_1_and_is_named(run):
    code, out = run({("stacks", "sBTC"): 0.0, ("base", "USDC"): 5.0, ("stellar", "XLM"): 0.0})
    assert code == 1
    assert [l for l in out.splitlines() if l.startswith("LOW")][0].split()[1] == "analyst"


def test_report_only_rows_are_never_low(run):
    code, _ = run({("stacks", "sBTC"): 0.9, ("base", "USDC"): 5.0, ("stellar", "XLM"): 0.0})
    assert code == 0


def test_an_unread_balance_exits_2_not_0(run):
    # A balance we could not read is not a healthy balance.
    code, out = run({("stacks", "sBTC"): OSError("timeout"), ("base", "USDC"): 5.0,
                     ("stellar", "XLM"): 0.0})
    assert code == 2 and "UNREAD" in out


def test_low_wins_over_unread(run):
    code, _ = run({("stacks", "sBTC"): OSError("timeout"), ("base", "USDC"): 0.2,
                   ("stellar", "XLM"): 0.0})
    assert code == 1


def test_json_output_carries_every_row(run):
    import json
    code, out = run({("stacks", "sBTC"): 0.9, ("base", "USDC"): 0.2, ("stellar", "XLM"): 1.0},
                    argv=["--json"])
    data = json.loads(out)
    assert code == 1 and data["low"] == 1 and len(data["wallets"]) == 3


def test_a_missing_wallet_list_exits_2(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cpb, "WALLETS_FILE", str(tmp_path / "absent.json"))
    monkeypatch.setattr(cpb.sys, "argv", ["check_payer_balances.py"])
    assert cpb.main() == 2 and "no usable list" in capsys.readouterr().out


def test_the_wallet_list_is_read_from_the_file(monkeypatch, tmp_path):
    f = tmp_path / "w.json"
    f.write_text('[{"wallet": "a", "chain": "base", "address": "0x1", "asset": "USDC", "floor": 1}]')
    monkeypatch.setattr(cpb, "WALLETS_FILE", str(f))
    assert cpb.load_wallets() == [("a", "base", "0x1", "USDC", 1)]
