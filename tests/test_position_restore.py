"""
重啟還原部位的回歸測試。

過去 bug：重啟後 entry_price / stop_loss 為 0，空單第一筆報價就被平倉 (price >= 0)，
多單立刻被當成獲利而啟動保本；BNF 的時間停損用 tz-aware 減 naive 會丟 TypeError。
"""
import os
import sys
from datetime import datetime

import pandas as pd
import pytest
import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import src.db_logger as db_logger
from src.strategies.dual_logic import DualTimeframeStrategy
from src.strategies.gatekeeper_bnf_b_5m import GatekeeperBNFB5mStrategy
from src.strategies.triple_confirm import TripleConfirmStrategy
from src.strategies.position_restore import load_restored_position

TW = pytz.timezone('Asia/Taipei')
NOW_TW = TW.localize(datetime(2026, 12, 7, 10, 0, 0))


class FakeContract:
    code = "TMFL6"


class FakePortfolio:
    def __init__(self, position, average_cost):
        self.detail = {'position': position, 'average_cost': average_cost,
                       'updated_at': datetime(2026, 12, 7, 9, 0, 0)}
        self.orders = []

    def get_virtual_position(self, name, code):
        return self.detail['position']

    def get_virtual_position_detail(self, name, code):
        return dict(self.detail)

    def set_virtual_position(self, strategy_name, contract_symbol, new_position, contract_obj=None, average_cost=0.0):
        self.orders.append((strategy_name, new_position, average_cost))
        self.detail['position'] = new_position
        return True


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    # 絕不碰真實 DB / Discord
    monkeypatch.setenv("DISABLE_NOTIFY", "true")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(db_logger, "get_open_trade", lambda name: None)
    monkeypatch.setattr(db_logger, "log_trade_exit", lambda **kw: None)
    for mod in ("src.strategies.dual_logic", "src.strategies.gatekeeper_bnf_b_5m", "src.strategies.triple_confirm"):
        monkeypatch.setattr(f"{mod}.log_trade_exit", lambda **kw: None)


# ---------------- load_restored_position ----------------
def test_restore_prefers_open_trade_with_matching_side():
    pf = FakePortfolio(-1, 23000.0)
    r = load_restored_position(pf, "S", "TMFL6", get_open_trade=lambda n: {
        'id': 42, 'side': 'Sell', 'entry_price': 22950.0, 'entry_time': datetime(2026, 12, 5, 13, 0)})
    assert r == {'position': -1, 'entry_price': 22950.0,
                 'entry_time': pd.Timestamp(2026, 12, 5, 13, 0), 'trade_id': 42}


def test_restore_ignores_open_trade_with_wrong_side():
    pf = FakePortfolio(1, 23000.0)
    r = load_restored_position(pf, "S", "TMFL6", get_open_trade=lambda n: {
        'id': 42, 'side': 'Sell', 'entry_price': 1.0, 'entry_time': None})
    assert r['entry_price'] == 23000.0 and r['trade_id'] == -1


def test_restore_flat_position():
    r = load_restored_position(FakePortfolio(0, 23000.0), "S", "TMFL6", get_open_trade=lambda n: None)
    assert r['position'] == 0


# ---------------- 重啟後第一筆報價不應誤平倉 ----------------
@pytest.mark.parametrize("side", [1, -1])
def test_dual_restart_does_not_exit_on_first_tick(side):
    pf = FakePortfolio(side, 23000.0)
    s = DualTimeframeStrategy(name="Gatekeeper-MXF-V1", portfolio=pf, contract=FakeContract())
    assert s.entry_price == 23000.0

    s.check_exit_signals(23010.0, NOW_TW, current_atr=100.0)

    assert pf.orders == []                       # 沒有送出平倉單
    assert (s.is_long if side > 0 else s.is_short)
    assert not s.break_even_triggered            # 不會因 entry_price=0 被當作大賺而啟動保本
    assert s.stop_loss == pytest.approx(23000.0 - side * 200.0)


def test_dual_restart_still_exits_when_stop_hit():
    pf = FakePortfolio(-1, 23000.0)
    s = DualTimeframeStrategy(name="Gatekeeper-MXF-V1", portfolio=pf, contract=FakeContract())
    s.check_exit_signals(23010.0, NOW_TW, current_atr=100.0)   # stop = 23200
    s.check_exit_signals(23250.0, NOW_TW, current_atr=100.0)
    assert pf.orders[-1][1] == 0 and not s.is_short
    assert s.trades[-1]['pnl'] == pytest.approx(-250.0)          # 損益以真實進場價計算


@pytest.mark.parametrize("side", [1, -1])
def test_triple_restart_does_not_exit_on_first_tick(side):
    pf = FakePortfolio(side, 23000.0)
    s = TripleConfirmStrategy(name="Triple-Confirm-60M", portfolio=pf, contract=FakeContract())
    s.check_exit_signals(23010.0, NOW_TW, current_atr=100.0)
    assert pf.orders == []
    assert not s.break_even_triggered
    assert s.stop_loss == pytest.approx(23000.0 - side * s.atr_stop_mult * 100.0)


@pytest.mark.parametrize("side", [1, -1])
def test_bnf_restart_does_not_exit_and_time_stop_is_tz_safe(side):
    pf = FakePortfolio(side, 23000.0)
    s = GatekeeperBNFB5mStrategy(name="Gatekeeper-BNF-B", portfolio=pf, contract=FakeContract())
    # SMA 設在遠離價格的位置，避免觸發均線出場
    sma = 23500.0 if side > 0 else 22500.0
    s.check_exit_signals(23010.0, NOW_TW, current_sma=sma, current_atr=30.0)   # 不應丟 TypeError
    assert pf.orders == []
    assert s.stop_loss == pytest.approx(23000.0 - side * 100.0)


def test_bnf_time_stop_with_aware_current_time():
    pf = FakePortfolio(1, 23000.0)
    s = GatekeeperBNFB5mStrategy(name="Gatekeeper-BNF-B", portfolio=pf, contract=FakeContract())
    s.entry_time = pd.Timestamp(2026, 12, 1, 9, 0)                 # naive (K 棒時間)
    s.check_exit_signals(23010.0, NOW_TW, current_sma=23500.0, current_atr=30.0)
    assert s.trades and s.trades[-1]['reason'].startswith("Time Stop")


def test_fresh_strategy_without_portfolio_is_flat():
    s = DualTimeframeStrategy(name="Gatekeeper-MXF-V1_Backtest")
    assert not s.is_long and not s.is_short and not s.needs_stop_init
