"""
整體系統回測 (直接驅動實盤策略類別，模擬 main.py 的逐筆流程)

與舊 src/backtest.py 的差異：
  - 舊版只呼叫 check_signals，從不呼叫 check_exit_signals → 進場後永遠不會出場，結果不可信。
  - 本版逐根 1 分K 模擬 on_quote：先做逐筆出場檢查 → K 棒完成時呼叫 check_signals → 再走完該分鐘價格路徑。
  - 使用與實盤相同的類別 (DualTimeframeStrategy / GatekeeperBNFB5mStrategy / TripleConfirmStrategy)、
    相同的 100 根 K 棒視窗、相同的 ATR / SMA 計算方式。

價格路徑 (每分鐘)：多單 O→L→H→C、空單 O→H→L→C (先走不利方向，偏保守)；
若停損價或 BNF 的 60MA 落在路徑區間內，會先在該價位觸發 (模擬第一筆穿越的 tick)。
進場成交價 = 訊號 K 棒完成後下一分鐘的開盤 (即實盤送出 IOC 單時的市價)。
每趟扣 cost 點 (手續費 + 期交稅 + 滑價)，損益以 TMF 每點 10 元換算。

用法：
  python src/backtest_system.py --strategy mxf  --trend daily
  python src/backtest_system.py --strategy bnf  --trend hourly
  python src/backtest_system.py --strategy triple
  --trend daily  ：預期設計，日 K Supertrend 判斷大趨勢
  --trend hourly ：修正前的實盤行為：KLineMaker(1440) 過去落入 timeframe>=60 分支，實際產生 60 分K (已修正)
"""
import argparse
import logging
import os
import sys
import time

import numpy as np
import pandas as pd

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_NOTIFY"] = "true"
os.environ.pop("DATABASE_URL", None)  # 回測絕不寫入資料庫
logging.disable(logging.CRITICAL)

from src.strategies.indicators import calculate_atr, calculate_supertrend

CACHE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "TXFR1_1m.csv")
RESULT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "results")
WINDOW = 100  # 與 KLineMaker deque(maxlen=100) 相同
POINT_VALUE = 10  # TMF 每點 10 元
OHLC = {'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'}


# ------------------------------------------------------------------
# K 棒 (與 KLineMaker 對齊方式一致)
# ------------------------------------------------------------------
def build_bars(df_1m: pd.DataFrame, key: pd.Series) -> pd.DataFrame:
    g = df_1m.groupby(key, sort=True)
    bars = g.agg(OHLC)
    bars.index.name = 'datetime'
    return bars.reset_index()


def supertrend_series(bars: pd.DataFrame, period=10, multiplier=3.0) -> np.ndarray:
    """與 indicators.calculate_supertrend 相同邏輯，一次算完整段序列 (每個位置 = 截至該根的趨勢)。"""
    atr = calculate_atr(bars, period).to_numpy()
    hl2 = ((bars['high'] + bars['low']) / 2).to_numpy()
    close = bars['close'].to_numpy()
    up = hl2 + multiplier * atr
    lo = hl2 - multiplier * atr
    trend = np.ones(len(bars), dtype=bool)
    for i in range(1, len(bars)):
        if close[i] > up[i - 1]:
            trend[i] = True
        elif close[i] < lo[i - 1]:
            trend[i] = False
        else:
            trend[i] = trend[i - 1]
            if trend[i] and lo[i] < lo[i - 1]:
                lo[i] = lo[i - 1]
            if not trend[i] and up[i] > up[i - 1]:
                up[i] = up[i - 1]
    trend[:period] = True  # 資料不足時 calculate_supertrend 回傳 None，策略預設偏多
    return trend


# ------------------------------------------------------------------
# 回測主體
# ------------------------------------------------------------------
def run(df_1m: pd.DataFrame, strategy_kind: str, trend_mode: str, cost: float, start=None):
    from src.strategies.dual_logic import DualTimeframeStrategy
    from src.strategies.gatekeeper_bnf_b_5m import GatekeeperBNFB5mStrategy
    from src.strategies.triple_confirm import TripleConfirmStrategy

    dt = df_1m['datetime']
    k5 = dt.dt.floor('5min')
    k60 = dt.dt.floor('h')
    kd = dt.dt.floor('D') if trend_mode == 'daily' else k60

    bars_5 = build_bars(df_1m, k5)
    bars_60 = build_bars(df_1m, k60)
    bars_d = build_bars(df_1m, kd)
    trend_d = supertrend_series(bars_d)

    # 預先算好每根已完成 K 棒對應的指標 (等同實盤每筆報價時重算最新值)
    atr60 = {p: calculate_atr(bars_60, p).to_numpy() for p in (10, 14)}
    sma5 = bars_5['close'].rolling(60).mean().to_numpy()
    atr5 = calculate_atr(bars_5, 14).to_numpy()

    name = {"mxf": "Gatekeeper-MXF-V1_Backtest", "bnf": "Gatekeeper-BNF-B_Backtest",
            "triple": "Triple-Confirm-60M_Backtest"}[strategy_kind]
    if strategy_kind == "mxf":
        strat = DualTimeframeStrategy(name=name)
    elif strategy_kind == "bnf":
        strat = GatekeeperBNFB5mStrategy(name=name)
    else:
        strat = TripleConfirmStrategy(name=name)
    is_5m = strategy_kind == "bnf"
    atr_period = getattr(strat, 'atr_period', 10)

    # 將每根 1 分K 對應到 bar 序號
    idx5 = np.searchsorted(bars_5['datetime'].to_numpy(), k5.to_numpy())
    idx60 = np.searchsorted(bars_60['datetime'].to_numpy(), k60.to_numpy())
    idxd = np.searchsorted(bars_d['datetime'].to_numpy(), kd.to_numpy())

    o, h, l, c = (df_1m[k].to_numpy(dtype=float) for k in ('open', 'high', 'low', 'close'))
    times = dt.to_numpy()
    start_ts = np.datetime64(pd.Timestamp(start)) if start else times[0]

    fills = []  # 實際成交價 (下一分鐘開盤)
    open_fill = None
    n_trades_seen = 0

    def exit_check(price, t, cur60, cur5):
        if is_5m:
            j = cur5 - 1  # 最新已完成 5m K
            if j < WINDOW // 2 or np.isnan(sma5[j]):
                return
            a = atr5[j] if not np.isnan(atr5[j]) else 20.0
            strat.check_exit_signals(price, t, float(sma5[j]), float(a))
        else:
            j = cur60 - 1
            a = atr60[atr_period][j] if j >= 0 and not np.isnan(atr60[atr_period][j]) else 20.0
            strat.check_exit_signals(price, t, float(a))

    def key_levels():
        lv = []
        if strat.is_long or strat.is_short:
            lv.append(strat.stop_loss)
            if is_5m:
                j = cur5 - 1
                if j >= 0 and not np.isnan(sma5[j]):
                    lv.append(sma5[j])
        return lv

    def walk(a, b, t, cur60, cur5):
        """價格從 a 走到 b：途中若穿越停損 / SMA，先在該價位觸發一次。"""
        for lv in sorted(key_levels(), reverse=bool(b < a)):
            if strat.is_long or strat.is_short:
                if min(a, b) < lv < max(a, b):
                    exit_check(float(lv), t, cur60, cur5)
        if strat.is_long or strat.is_short:
            exit_check(b, t, cur60, cur5)

    t0 = time.time()
    prev5 = prev60 = prevd = -1
    for i in range(len(df_1m)):
        t = pd.Timestamp(times[i])
        cur5, cur60, curd = idx5[i], idx60[i], idxd[i]

        # (a) 本分鐘第一筆報價：先做逐筆出場檢查
        if strat.is_long or strat.is_short:
            exit_check(o[i], t, cur60, cur5)

        # (b) K 棒完成 → 策略訊號 (只在回測區間內才允許進場)
        completed = (cur5 != prev5) if is_5m else (cur60 != prev60)
        if completed and i > 0 and times[i] >= start_ts:
            jd = curd - 1  # 最新「已完成」的趨勢 K 棒 (目前這根尚未收完)
            bull = bool(trend_d[jd]) if jd >= 0 else True
            was_flat = not (strat.is_long or strat.is_short)
            if is_5m:
                j = cur5 - 1
                win = bars_5.iloc[max(0, j - WINDOW + 1): j + 1]
                strat.check_signals(win, None, precalc_bullish_1d=bull)
            else:
                j = cur60 - 1
                win = bars_60.iloc[max(0, j - WINDOW + 1): j + 1]
                if strategy_kind == "mxf":
                    strat.check_signals(win, bars_d.iloc[:1], precalc_bullish_1d=bull)
                else:
                    # 與實盤相同：傳入已完成的日K (KLineMaker deque 100 根)，供日線 60MA 濾網使用
                    win_d = bars_d.iloc[max(0, jd - WINDOW + 1): jd + 1] if jd >= 0 else bars_d.iloc[:0]
                    strat.check_signals(win, win_d)
            if was_flat and (strat.is_long or strat.is_short):
                open_fill = o[i]
            # Triple 的均線出場在 check_signals 內 (K 棒收盤)，以此刻價格成交
        prev5, prev60, prevd = cur5, cur60, curd

        # (c) 走完這分鐘的價格路徑
        if strat.is_long or strat.is_short:
            if strat.is_long:
                walk(o[i], l[i], t, cur60, cur5); walk(l[i], h[i], t, cur60, cur5); walk(h[i], c[i], t, cur60, cur5)
            else:
                walk(o[i], h[i], t, cur60, cur5); walk(h[i], l[i], t, cur60, cur5); walk(l[i], c[i], t, cur60, cur5)

        # 記錄新完成交易的實際進場成交價
        while n_trades_seen < len(strat.trades):
            fills.append(open_fill)
            n_trades_seen += 1

    # 期末未平倉以最後收盤計
    if strat.is_long or strat.is_short:
        direction = 'Long' if strat.is_long else 'Short'
        pnl = (c[-1] - strat.entry_price) * (1 if strat.is_long else -1)
        strat.trades.append(dict(strategy=name, direction=direction, entry_time=strat.entry_time,
                                 exit_time=pd.Timestamp(times[-1]), entry_price=strat.entry_price,
                                 exit_price=c[-1], pnl=pnl, reason='Open at End'))
        fills.append(open_fill)

    tr = pd.DataFrame(strat.trades)
    if tr.empty:
        return tr, time.time() - t0
    sign = np.where(tr['direction'] == 'Long', 1, -1)
    tr['fill_price'] = [f if f is not None else e for f, e in zip(fills, tr['entry_price'])]
    tr['gross_pts'] = (tr['exit_price'] - tr['fill_price']) * sign
    tr['net_pts'] = tr['gross_pts'] - cost
    return tr, time.time() - t0


# ------------------------------------------------------------------
# 報表
# ------------------------------------------------------------------
def summarize(tr: pd.DataFrame) -> dict:
    if tr.empty:
        return dict(trades=0)
    pnl = tr['net_pts']
    eq = pnl.cumsum()
    dd = (eq - eq.cummax()).min()
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    pf = wins.sum() / -losses.sum() if losses.sum() < 0 else np.inf
    return dict(
        trades=len(tr), win_rate=round(len(wins) / len(tr) * 100, 1),
        net_pts=round(pnl.sum(), 0), gross_pts=round(tr['gross_pts'].sum(), 0),
        net_twd=round(pnl.sum() * POINT_VALUE, 0),
        avg_win=round(wins.mean(), 1) if len(wins) else 0, avg_loss=round(losses.mean(), 1) if len(losses) else 0,
        profit_factor=round(pf, 2), max_dd_pts=round(dd, 0),
    )


def yearly(tr: pd.DataFrame) -> pd.DataFrame:
    if tr.empty:
        return pd.DataFrame()
    y = pd.to_datetime(tr['exit_time']).dt.year
    return tr.groupby(y).agg(trades=('net_pts', 'size'), net_pts=('net_pts', 'sum'),
                             win_rate=('net_pts', lambda s: round((s > 0).mean() * 100, 1)))


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument('--strategy', choices=['mxf', 'bnf', 'triple'], required=True)
    ap.add_argument('--trend', choices=['daily', 'hourly'], default='daily')
    ap.add_argument('--cost', type=float, default=6.0)
    ap.add_argument('--start', default='2023-03-01', help='回測起點 (之前的資料只用於指標暖機)')
    ap.add_argument('--csv', default=CACHE)
    args = ap.parse_args()

    df = pd.read_csv(args.csv, parse_dates=['datetime']).sort_values('datetime').reset_index(drop=True)
    tr, secs = run(df, args.strategy, args.trend, args.cost, args.start)
    label = f"{args.strategy}_{args.trend}" if args.strategy != 'triple' else 'triple'
    print(f"=== {label} | {df['datetime'].min():%Y-%m-%d} ~ {df['datetime'].max():%Y-%m-%d} "
          f"| 回測起點 {args.start} | 每趟扣 {args.cost} 點 | 耗時 {secs:.0f}s ===")
    print(summarize(tr))
    print(yearly(tr).to_string())
    if not tr.empty:
        print(tr['reason'].value_counts().to_string())
        os.makedirs(RESULT_DIR, exist_ok=True)
        tr.to_csv(os.path.join(RESULT_DIR, f"system_trades_{label}.csv"), index=False, encoding='utf-8-sig')


if __name__ == '__main__':
    main()
