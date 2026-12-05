"""
Triple-Confirm 三重確認策略 回測（台指期連續月 TXFR1，點數與 TMF 相同）

用法：
  python src/backtest_triple.py                      # 預設 60 分K，2020-03 至今
  python src/backtest_triple.py --tf 1D              # 日K
  python src/backtest_triple.py --long-only          # 只做多
  python src/backtest_triple.py --csv data/x.csv     # 用既有 1 分K CSV（欄位 datetime,open,high,low,close,volume）
  python src/backtest_triple.py --sweep              # 掃風控參數

第一次執行會用 Shioaji 分段抓 1 分K，存到 data/TXFR1_1m.csv，之後只補新資料。

回測規則（避免偷看未來）：
  - 訊號在 K 棒收盤確認，下一根 K 棒「開盤價」進場
  - 停損用 K 棒高低點判斷；開盤就跳過停損則以開盤價出場
  - 均線出場在收盤確認，下一根開盤出場
  - 每趟扣 cost 點（預設 6 點 ≈ TMF 手續費 + 期交稅 + 滑價）
"""
import argparse
import itertools
import os
import sys
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DISABLE_NOTIFY"] = "true"

from src.strategies.triple_confirm import compute_triple_confirm  # noqa: E402

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
RESULT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "results")
CACHE = os.path.join(DATA_DIR, "TXFR1_1m.csv")
OHLC = {'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'}


# ------------------------------------------------------------------
# 資料
# ------------------------------------------------------------------
def fetch_txf_1m(start: str) -> pd.DataFrame:
    """用 Shioaji 分段抓 TXFR1 1 分K，並做增量快取"""
    os.makedirs(DATA_DIR, exist_ok=True)
    cached = pd.DataFrame()
    if os.path.exists(CACHE):
        cached = pd.read_csv(CACHE, parse_dates=['datetime'])
        if not cached.empty:
            start = (cached['datetime'].max() - timedelta(days=1)).strftime('%Y-%m-%d')
            print(f"已有快取 {len(cached)} 筆，從 {start} 開始補資料")

    # 抓歷史 K 線不需要 CA 憑證：只用 API Key 登入，憑證過期也能回測
    import shioaji as sj
    from src.config import settings
    api = sj.Shioaji(simulation=False)
    api.login(api_key=settings.api_key, secret_key=settings.secret_key)
    try:
        contract = api.Contracts.Futures.TXF.TXFR1
    except Exception:
        contract = next(c for c in api.Contracts.Futures.TXF if c.code.endswith("R1"))
    print(f"資料合約：{contract.code}")

    frames = []
    cur = datetime.strptime(start, '%Y-%m-%d')
    end = datetime.now()
    while cur <= end:
        nxt = min(cur + timedelta(days=27), end)  # Shioaji kbars 單次上限 30 天
        try:
            kb = api.kbars(contract=contract, start=cur.strftime('%Y-%m-%d'), end=nxt.strftime('%Y-%m-%d'))
            df = pd.DataFrame({
                'datetime': pd.to_datetime(kb.ts), 'open': kb.Open, 'high': kb.High,
                'low': kb.Low, 'close': kb.Close, 'volume': kb.Volume,
            })
            print(f"  {cur:%Y-%m-%d} ~ {nxt:%Y-%m-%d}: {len(df)} 筆")
            frames.append(df)
        except Exception as e:
            print(f"  {cur:%Y-%m-%d} 抓取失敗: {e}")
        cur = nxt + timedelta(days=1)
    try:
        api.logout()
    except Exception:
        pass

    all_df = pd.concat([cached] + frames, ignore_index=True) if frames else cached
    all_df = all_df.drop_duplicates('datetime').sort_values('datetime').reset_index(drop=True)
    all_df.to_csv(CACHE, index=False)
    print(f"快取更新完成：{len(all_df)} 筆 → {CACHE}")
    return all_df


def resample(df_1m: pd.DataFrame, tf: str) -> pd.DataFrame:
    rule = {'60': '60min', '60m': '60min', '1D': '1D', '1d': '1D'}[tf]
    d = df_1m.set_index('datetime').resample(rule, label='left', closed='left').apply(OHLC).dropna()
    return d.reset_index()


# ------------------------------------------------------------------
# 回測引擎
# ------------------------------------------------------------------
def run_backtest(bars: pd.DataFrame, atr_stop=2.0, be=120.0, trail=2.0, ma_exit=3,
                 allow_short=True, cost=6.0, params=None):
    ind = compute_triple_confirm(bars, params)
    o, h, l, c = (ind[k].to_numpy() for k in ('open', 'high', 'low', 'close'))
    ma, atr = ind['ma'].to_numpy(), ind['atr'].to_numpy()
    ls, ss = ind['long_signal'].to_numpy(), ind['short_signal'].to_numpy()
    ts = ind['datetime'].to_numpy()

    trades = []
    pos = 0
    entry = stop = ext = 0.0
    entry_t = None
    be_on = False
    beyond = 0
    pending_entry = 0
    pending_exit = None

    def close_trade(px, t, reason):
        nonlocal pos
        pnl = (px - entry) * pos - cost
        trades.append(dict(direction='Long' if pos > 0 else 'Short', entry_time=entry_t, exit_time=t,
                           entry_price=entry, exit_price=px, pnl=pnl, reason=reason))
        pos = 0

    for i in range(1, len(ind)):
        a = atr[i - 1] if not np.isnan(atr[i - 1]) else 20.0

        # 1) 開盤：處理上一根留下的委託
        if pending_exit and pos != 0:
            close_trade(o[i], ts[i], pending_exit)
        pending_exit = None
        if pending_entry and pos == 0:
            pos = pending_entry
            entry, entry_t = o[i], ts[i]
            stop = entry - pos * atr_stop * a
            ext = entry
            be_on, beyond = False, 0
        pending_entry = 0

        # 2) 盤中：停損 / 保本 / 移動停利
        if pos > 0:
            if o[i] <= stop:
                close_trade(o[i], ts[i], 'Gap Stop')
            elif l[i] <= stop:
                close_trade(stop, ts[i], 'Trailing Stop' if stop > entry else ('Break Even' if be_on else 'Stop Loss'))
            else:
                ext = max(ext, h[i])
                if not be_on and ext - entry >= be:
                    be_on, stop = True, max(stop, entry)
                if be_on:
                    stop = max(stop, ext - trail * a)
        elif pos < 0:
            if o[i] >= stop:
                close_trade(o[i], ts[i], 'Gap Stop')
            elif h[i] >= stop:
                close_trade(stop, ts[i], 'Trailing Stop' if stop < entry else ('Break Even' if be_on else 'Stop Loss'))
            else:
                ext = min(ext, l[i])
                if not be_on and entry - ext >= be:
                    be_on, stop = True, min(stop, entry)
                if be_on:
                    stop = min(stop, ext + trail * a)

        # 3) 收盤：均線出場 / 進場訊號
        if pos != 0:
            is_beyond = c[i] < ma[i] if pos > 0 else c[i] > ma[i]
            beyond = beyond + 1 if is_beyond else 0
            if beyond >= ma_exit:
                pending_exit = f'MA Exit ({ma_exit})'
        else:
            if ls[i]:
                pending_entry = 1
            elif allow_short and ss[i]:
                pending_entry = -1

    if pos != 0:
        close_trade(c[-1], ts[-1], 'Open at End')
    return pd.DataFrame(trades)


def summarize(tr: pd.DataFrame, point_value=10):
    if tr.empty:
        return dict(trades=0)
    eq = tr['pnl'].cumsum()
    dd = (eq - eq.cummax()).min()
    wins, losses = tr.loc[tr.pnl > 0, 'pnl'], tr.loc[tr.pnl <= 0, 'pnl']
    pf = wins.sum() / abs(losses.sum()) if losses.sum() != 0 else np.inf
    return dict(
        trades=len(tr), win_rate=round(len(wins) / len(tr) * 100, 1),
        total_pts=round(tr.pnl.sum(), 0), avg_pts=round(tr.pnl.mean(), 1),
        avg_win=round(wins.mean(), 1) if len(wins) else 0, avg_loss=round(losses.mean(), 1) if len(losses) else 0,
        profit_factor=round(pf, 2), max_dd_pts=round(dd, 0),
        total_ntd_per_TMF=int(tr.pnl.sum() * point_value),
    )


def report(tr: pd.DataFrame, title: str):
    print(f"\n===== {title} =====")
    s = summarize(tr)
    for k, v in s.items():
        print(f"  {k:>18}: {v}")
    if tr.empty:
        return
    tr = tr.copy()
    tr['year'] = pd.to_datetime(tr['exit_time']).dt.year
    print("\n  [逐年]")
    print(tr.groupby('year')['pnl'].agg(trades='count', total='sum',
                                        win_rate=lambda x: round((x > 0).mean() * 100, 1)).to_string())
    print("\n  [多空]")
    print(tr.groupby('direction')['pnl'].agg(trades='count', total='sum', avg='mean').round(1).to_string())
    print("\n  [出場原因]")
    print(tr.groupby('reason')['pnl'].agg(trades='count', total='sum', avg='mean').round(1).to_string())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--tf', default='60', help='60 或 1D')
    ap.add_argument('--start', default='2020-03-02')
    ap.add_argument('--csv', default=None)
    ap.add_argument('--long-only', action='store_true')
    ap.add_argument('--cost', type=float, default=6.0)
    ap.add_argument('--sweep', action='store_true')
    args = ap.parse_args()

    if args.csv:
        df_1m = pd.read_csv(args.csv, parse_dates=['datetime'])
    else:
        df_1m = fetch_txf_1m(args.start)
    df_1m = df_1m[df_1m['datetime'] >= args.start]
    bars = resample(df_1m, args.tf)
    print(f"{args.tf} K 棒數：{len(bars)}（{bars.datetime.min():%Y-%m-%d} ~ {bars.datetime.max():%Y-%m-%d}）")

    os.makedirs(RESULT_DIR, exist_ok=True)
    allow_short = not args.long_only

    if args.sweep:
        rows = []
        for atr_stop, be, trail, ma_exit in itertools.product([1.5, 2.0, 3.0], [80, 120, 200], [1.5, 2.0, 3.0], [2, 3, 5]):
            tr = run_backtest(bars, atr_stop, be, trail, ma_exit, allow_short, args.cost)
            rows.append(dict(atr_stop=atr_stop, be=be, trail=trail, ma_exit=ma_exit, **summarize(tr)))
        res = pd.DataFrame(rows).sort_values('total_pts', ascending=False)
        path = os.path.join(RESULT_DIR, f"triple_sweep_{args.tf}.csv")
        res.to_csv(path, index=False, encoding='utf-8-sig')
        print(res.head(15).to_string(index=False))
        print(f"\n全部結果：{path}")
        print("⚠️ 最佳參數是『對過去最好』，請再用不同年份驗證，避免過度最佳化。")
        return

    tr = run_backtest(bars, allow_short=allow_short, cost=args.cost)
    report(tr, f"Triple-Confirm {args.tf} {'多空' if allow_short else '只做多'}（每趟扣 {args.cost} 點）")
    path = os.path.join(RESULT_DIR, f"triple_trades_{args.tf}.csv")
    tr.to_csv(path, index=False, encoding='utf-8-sig')
    print(f"\n交易明細：{path}")


if __name__ == '__main__':
    main()
