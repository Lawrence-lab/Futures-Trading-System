"""allow_entry=False 時，策略即使出現進場訊號也不可開新倉 (但仍可管理既有部位出場)。"""
import os
import sys
from datetime import datetime, timedelta

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import src.db_logger as db_logger
from src.strategies.dual_logic import DualTimeframeStrategy
from src.strategies.gatekeeper_bnf_b_5m import GatekeeperBNFB5mStrategy


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setenv("DISABLE_NOTIFY", "true")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(db_logger, "get_open_trade", lambda name: None)


def bars(closes, opens=None, volumes=None, step=timedelta(minutes=60)):
    t0 = datetime(2026, 12, 1, 9, 0)
    opens = opens or closes
    volumes = volumes or [100] * len(closes)
    return pd.DataFrame({
        'datetime': [t0 + i * step for i in range(len(closes))],
        'open': opens, 'high': [max(o, c) + 5 for o, c in zip(opens, closes)],
        'low': [min(o, c) - 5 for o, c in zip(opens, closes)],
        'close': closes, 'volume': volumes,
    })


def mxf_signal_frame():
    closes = [20000 + 10 * i for i in range(60)]
    opens = [c - 8 for c in closes]  # 收紅K
    return bars(closes, opens)


@pytest.mark.parametrize("allow, expect_long", [(True, True), (False, False)])
def test_mxf_respects_allow_entry(allow, expect_long):
    s = DualTimeframeStrategy(name="Gatekeeper-MXF-V1_Backtest")
    s.adx_threshold = -1  # 排除 ADX 濾網，只測開關
    s.allow_entry = allow
    df = mxf_signal_frame()
    s.check_signals(df, df.iloc[:1], precalc_bullish_1d=True, precalc_signal_60m="Buy")
    assert s.is_long is expect_long


def bnf_signal_frame():
    closes = [20000.0] * 79 + [19500.0]       # 最後一根大跌：乖離 < -1.5%
    volumes = [100] * 79 + [1000]             # 爆量 > 2 倍均量
    return bars(closes, volumes=volumes, step=timedelta(minutes=5))


@pytest.mark.parametrize("allow, expect_long", [(True, True), (False, False)])
def test_bnf_respects_allow_entry(allow, expect_long):
    s = GatekeeperBNFB5mStrategy(name="Gatekeeper-BNF-B_Backtest")
    s.allow_entry = allow
    s.check_signals(bnf_signal_frame(), None, precalc_bullish_1d=True)
    assert s.is_long is expect_long


def test_paused_strategy_still_exits_existing_position():
    s = DualTimeframeStrategy(name="Gatekeeper-MXF-V1_Backtest")
    s.allow_entry = False
    s.is_long, s.entry_price, s.stop_loss, s.highest_price = True, 20000.0, 19800.0, 20000.0
    s.entry_time = datetime(2026, 12, 1, 9, 0)
    s.check_exit_signals(19790.0, datetime(2026, 12, 1, 10, 0), current_atr=100.0)
    assert not s.is_long and s.trades[-1]['reason'] == "Stop Loss"
