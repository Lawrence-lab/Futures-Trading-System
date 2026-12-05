"""Triple-Confirm 方案 B：參數、日線 60MA 順勢濾網、均線出場停用。"""
import os
import sys
from datetime import datetime, timedelta

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import src.db_logger as db_logger
import src.strategies.triple_confirm as tc


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setenv("DISABLE_NOTIFY", "true")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(db_logger, "get_open_trade", lambda name: None)


def frame_60m(n=80, price=20000.0):
    t0 = datetime(2026, 12, 1, 9, 0)
    return pd.DataFrame({
        'datetime': [t0 + timedelta(hours=i) for i in range(n)],
        'open': [price] * n, 'high': [price + 10] * n, 'low': [price - 10] * n,
        'close': [price] * n, 'volume': [100] * n,
    })


def daily(n, last_close, base=20000.0):
    closes = [base] * (n - 1) + [last_close]
    t0 = datetime(2026, 8, 1)
    return pd.DataFrame({'datetime': [t0 + timedelta(days=i) for i in range(n)],
                         'open': closes, 'high': closes, 'low': closes, 'close': closes, 'volume': [1] * n})


@pytest.fixture
def force_signal(monkeypatch):
    """讓最後一根 60m K 出現指定方向的三重確認訊號，只測濾網邏輯。"""
    def _force(side):
        real = tc.compute_triple_confirm

        def fake(df, p=None):
            out = real(df, p)
            out['long_signal'] = False
            out['short_signal'] = False
            out.loc[out.index[-1], 'long_signal' if side > 0 else 'short_signal'] = True
            out['atr'] = out['atr'].fillna(50.0)
            return out
        monkeypatch.setattr(tc, "compute_triple_confirm", fake)
    return _force


def test_plan_b_parameters():
    s = tc.TripleConfirmStrategy(name="Triple-Confirm-60M_Backtest")
    assert (s.atr_stop_mult, s.be_threshold, s.trailing_atr_mult, s.ma_exit_bars, s.trend_ma_len) == (3.0, 160.0, 2.5, None, 60)


@pytest.mark.parametrize("side, last_close, expect", [
    (1, 21000.0, "long"),     # 收盤在 60MA 之上：允許做多
    (1, 19000.0, None),       # 在 60MA 之下：擋掉多單
    (-1, 19000.0, "short"),   # 在 60MA 之下：允許做空
    (-1, 21000.0, None),      # 在 60MA 之上：擋掉空單
])
def test_daily_60ma_filter(force_signal, side, last_close, expect):
    force_signal(side)
    s = tc.TripleConfirmStrategy(name="Triple-Confirm-60M_Backtest")
    s.check_signals(frame_60m(), daily(70, last_close))
    got = "long" if s.is_long else "short" if s.is_short else None
    assert got == expect


def test_insufficient_daily_history_blocks_entry(force_signal):
    force_signal(1)
    s = tc.TripleConfirmStrategy(name="Triple-Confirm-60M_Backtest")
    s.check_signals(frame_60m(), daily(30, 21000.0))
    assert not s.is_long
    s.check_signals(frame_60m(), None)
    assert not s.is_long


def test_initial_stop_is_three_atr(force_signal):
    force_signal(1)
    s = tc.TripleConfirmStrategy(name="Triple-Confirm-60M_Backtest")
    df = frame_60m()
    s.check_signals(df, daily(70, 21000.0))
    atr = float(tc.compute_triple_confirm(df)['atr'].iloc[-1])
    assert s.stop_loss == pytest.approx(s.entry_price - 3.0 * atr)


def test_ma_exit_disabled_keeps_position():
    s = tc.TripleConfirmStrategy(name="Triple-Confirm-60M_Backtest")
    s.is_long, s.entry_price, s.stop_loss = True, 25000.0, 1.0   # 價格遠在 20MA 下方
    for _ in range(5):
        s.check_signals(frame_60m(price=20000.0), daily(70, 21000.0))
    assert s.is_long and s.trades == []


def test_allow_entry_false_blocks_new_position(force_signal):
    force_signal(1)
    s = tc.TripleConfirmStrategy(name="Triple-Confirm-60M_Backtest")
    s.allow_entry = False
    s.check_signals(frame_60m(), daily(70, 21000.0))
    assert not s.is_long
