"""
Triple-Confirm 三重確認策略 (期貨版，多空雙向)

進場（K 棒收盤確認，三條件同時成立）
  做多：MACD 柱狀體由負轉正 + 布林通道開口放大 + 收盤站上「上揚」的 20MA
  做空：MACD 柱狀體由正轉負 + 布林通道開口放大 + 收盤跌破「下彎」的 20MA

出場（先到先出）
  1. 初始停損：進場價 -/+ atr_stop_mult * ATR
  2. 保本：獲利達 be_threshold 點後，停損至少移到成本
  3. 移動停利：保本後，停損 = 最高(低)價 -/+ trailing_atr_mult * ATR
  4. 均線出場：連續 ma_exit_bars 根 K 棒收在 20MA 另一側（股票版「跌破月線三日站不回」的期貨對應），預設停用

順勢濾網：只在前一完成交易日收盤位於日線 60MA 同側時進場（多在上、空在下）

compute_triple_confirm() 是純函式，回測與實盤共用，確保兩邊訊號一致。
"""
import logging
from datetime import datetime

import numpy as np
import pandas as pd

from .indicators import calculate_atr
from src.discord_notify import send_discord_message
from src.db_logger import log_trade_entry, log_trade_exit
from .position_restore import load_restored_position, to_naive_tw


# ------------------------------------------------------------------
# 指標與訊號（純函式）
# ------------------------------------------------------------------
DEFAULT_PARAMS = dict(
    fast=12, slow=26, signal=9,      # MACD
    bb_len=20, bb_k=2.0,             # 布林通道
    ma_len=20, ma_up_bars=1,         # 20MA 與「上揚」比較根數
    atr_len=14,
)


def compute_triple_confirm(df: pd.DataFrame, p: dict = None) -> pd.DataFrame:
    """
    輸入含 open/high/low/close/volume 的 DataFrame（已完成的 K 棒），
    回傳加上指標欄位與 long_signal / short_signal 的新 DataFrame。
    與 XQ 一致：MACD 用加權收盤價 (H+L+2C)/4，布林用母體標準差。
    """
    p = {**DEFAULT_PARAMS, **(p or {})}
    out = df.copy()

    wclose = (out['high'] + out['low'] + 2 * out['close']) / 4.0
    ema_fast = wclose.ewm(span=p['fast'], adjust=False).mean()
    ema_slow = wclose.ewm(span=p['slow'], adjust=False).mean()
    out['dif'] = ema_fast - ema_slow
    out['dea'] = out['dif'].ewm(span=p['signal'], adjust=False).mean()
    out['osc'] = out['dif'] - out['dea']

    mid = out['close'].rolling(p['bb_len']).mean()
    std = out['close'].rolling(p['bb_len']).std(ddof=0)
    out['bb_up'] = mid + p['bb_k'] * std
    out['bb_dn'] = mid - p['bb_k'] * std
    out['bb_bw'] = (out['bb_up'] - out['bb_dn']) / mid * 100

    out['ma'] = out['close'].rolling(p['ma_len']).mean()
    out['atr'] = calculate_atr(out, period=p['atr_len'])

    osc_prev = out['osc'].shift(1)
    expand = (
        (out['bb_bw'] > out['bb_bw'].shift(1))
        & (out['bb_up'] > out['bb_up'].shift(1))
        & (out['bb_dn'] < out['bb_dn'].shift(1))
    )
    ma_ref = out['ma'].shift(p['ma_up_bars'])

    out['long_signal'] = (
        (out['osc'] > 0) & (osc_prev <= 0) & expand
        & (out['close'] > out['ma']) & (out['ma'] > ma_ref)
    )
    out['short_signal'] = (
        (out['osc'] < 0) & (osc_prev >= 0) & expand
        & (out['close'] < out['ma']) & (out['ma'] < ma_ref)
    )
    # 暖機期不足時不給訊號
    warm = max(p['slow'] + p['signal'], p['bb_len'], p['ma_len'] + p['ma_up_bars']) + 1
    out.iloc[:warm, out.columns.get_loc('long_signal')] = False
    out.iloc[:warm, out.columns.get_loc('short_signal')] = False
    return out


# ------------------------------------------------------------------
# 實盤策略類別（介面與 DualTimeframeStrategy 相同，可直接放進 strategies_60m）
# ------------------------------------------------------------------
class TripleConfirmStrategy:
    def __init__(self, name="Triple-Confirm-60M", portfolio=None, contract=None, params=None):
        self.name = name
        self.portfolio = portfolio
        self.contract = contract
        self.params = {**DEFAULT_PARAMS, **(params or {})}

        restored = load_restored_position(self.portfolio, self.name, self.contract.code if self.contract else None)
        self.is_long = restored['position'] > 0
        self.is_short = restored['position'] < 0

        self.entry_price = restored['entry_price']
        self.entry_time = restored['entry_time']
        self.highest_price = self.entry_price
        self.lowest_price = self.entry_price if self.entry_price > 0 else float('inf')
        self.stop_loss = 0.0
        self.break_even_triggered = False
        self.bars_beyond_ma = 0
        self.current_db_trade_id = restored['trade_id']
        self.trades = []
        self.atr_period = self.params['atr_len']  # main.py 依此計算逐筆出場用的 60m ATR

        # 風控參數 (方案 B，2026-12 walk-forward 驗證：2023-03~2024-12 樣本內 / 2025-01~2026-12 樣本外)
        # 停損放寬到 3 x ATR、保本 160 點、移動停利 2.5 x ATR、取消均線出場 (回測中平均每筆 -78 點)
        self.atr_stop_mult = 3.0       # 初始停損 = 3 x ATR
        self.be_threshold = 160.0      # 獲利 160 點啟動保本
        self.trailing_atr_mult = 2.5   # 移動停利 = 2.5 x ATR
        self.ma_exit_bars = None       # None = 不使用均線出場
        self.allow_short = True
        # 進場開關：False 時只管理既有部位的出場，不再開新倉 (main.py 依 ENABLE_TRIPLE_CONFIRM 設定)
        self.allow_entry = True
        # 日線順勢濾網：前一個已完成交易日收盤 > 日線 60MA 才做多，< 60MA 才做空；None = 不使用
        # 回測中最大回撤約減半，代價是獲利減少約三成
        self.trend_ma_len = 60
        self._trend_warned = False

        # 重啟時若已有部位：進場價已從 DB 還原，停損待第一筆報價 / K 棒以當下 ATR 重設
        self.needs_stop_init = self.is_long or self.is_short

    # ---------------- 工具 ----------------
    def _live(self):
        return "Backtest" not in self.name and "Opt" not in self.name

    def _notify(self, msg):
        logging.info(msg)
        if self._live():
            send_discord_message(msg)

    def _init_restored_stop(self, current_price, atr):
        """重啟後第一筆報價 / K 棒：以還原的進場價 (查不到則用目前價格) 與 ATR 重設初始停損。"""
        self.needs_stop_init = False
        if atr is None or pd.isna(atr) or atr <= 0:
            atr = 20.0
        if self.entry_price <= 0:
            self.entry_price = current_price
        if self.entry_time is None:
            self.entry_time = to_naive_tw(pd.Timestamp.now(tz='Asia/Taipei'))
        side = 1 if self.is_long else -1
        self.highest_price = max(self.entry_price, current_price)
        self.lowest_price = min(self.entry_price, current_price)
        self.stop_loss = self.entry_price - side * self.atr_stop_mult * atr
        self.break_even_triggered = False
        self._notify(f"♻️ [{self.name}] 重啟還原{'多' if side > 0 else '空'}單 | 進場價: {self.entry_price} | "
                     f"目前價格: {current_price} | 停損重設為: {self.stop_loss:.0f}")

    def _daily_trend(self, df_1d):
        """
        回傳 +1 (前一完成日收盤在日線 MA 之上)、-1 (之下)，資料不足回傳 None。
        df_1d 只含已完成的日K，最後一列即前一個完成交易日。資料不足時保守處理：不進場。
        """
        n = self.trend_ma_len
        if df_1d is None or len(df_1d) < n:
            if not self._trend_warned:
                self._trend_warned = True
                have = 0 if df_1d is None else len(df_1d)
                self._notify(f"⚠️ [{self.name}] 日K 只有 {have} 根，不足 {n} 根計算日線 {n}MA，濾網生效前暫不進場")
            return None
        closes = df_1d['close'].astype(float)
        ma = closes.iloc[-n:].mean()
        return 1 if closes.iloc[-1] > ma else -1

    def _set_position(self, new_pos, price):
        if not (self._live() and self.portfolio and self.contract):
            return True
        try:
            return self.portfolio.set_virtual_position(
                strategy_name=self.name,
                contract_symbol=self.contract.code,
                new_position=new_pos,
                contract_obj=self.contract,
                average_cost=price,
            )
        except Exception as e:
            logging.error(f"❌ [{self.name}] 委託失敗: {e}")
            return False

    # ---------------- K 棒收盤：進場 + 均線出場 ----------------
    def check_signals(self, df_60m, df_1d=None, precalc_bullish_1d=None, precalc_signal_60m=None):
        if df_60m is None or df_60m.empty or len(df_60m) < 60:
            return
        ind = compute_triple_confirm(df_60m, self.params)
        bar = ind.iloc[-1]
        price = float(bar['close'])
        atr = float(bar['atr']) if not pd.isna(bar['atr']) else 20.0
        now = bar.get('datetime', datetime.now())

        # 重啟後還原部位 (正常情況下逐筆報價已先處理過，這裡是保險)
        if self.needs_stop_init:
            self._init_restored_stop(price, atr)

        # 已有部位：檢查均線出場 (ma_exit_bars 為 None 時停用)
        if self.is_long or self.is_short:
            if self.ma_exit_bars:
                beyond = price < bar['ma'] if self.is_long else price > bar['ma']
                self.bars_beyond_ma = self.bars_beyond_ma + 1 if beyond else 0
                if self.bars_beyond_ma >= self.ma_exit_bars:
                    self._exit(price, now, f"MA Exit ({self.ma_exit_bars} bars beyond 20MA)")
            return

        # 空手：檢查進場
        if not self.allow_entry:
            return
        side = 0
        if bool(bar['long_signal']):
            side = 1
        elif self.allow_short and bool(bar['short_signal']):
            side = -1
        if side == 0:
            return

        # 日線 60MA 順勢濾網
        if self.trend_ma_len:
            trend = self._daily_trend(df_1d)
            if trend is None or trend != side:
                return

        if not self._set_position(side, price):
            return

        self.is_long, self.is_short = side > 0, side < 0
        self.entry_price = price
        self.entry_time = now
        self.highest_price = self.lowest_price = price
        self.stop_loss = price - side * self.atr_stop_mult * atr
        self.break_even_triggered = False
        self.bars_beyond_ma = 0

        direction = "做多" if side > 0 else "做空"
        self._notify(
            f"🚨 【{self.name}】三重確認{direction} 1 口\n點位：{price}\n"
            f"MACD柱：{bar['osc']:.2f}｜布林帶寬：{bar['bb_bw']:.2f}%｜20MA：{bar['ma']:.0f}\n"
            f"停損：{self.stop_loss:.0f}"
        )
        if self._live():
            self.current_db_trade_id = log_trade_entry(
                strategy_name=self.name,
                side="Buy" if side > 0 else "Sell",
                entry_price=float(price),
                entry_time=now,
                entry_reason=f"Triple-Confirm {direction}",
            )

    # ---------------- 逐筆報價：停損 / 保本 / 移動停利 ----------------
    def check_exit_signals(self, current_price: float, current_time: datetime, current_atr: float = 20.0):
        if not (self.is_long or self.is_short):
            return
        if current_atr is None or pd.isna(current_atr) or current_atr <= 0:
            current_atr = 20.0
        if self.needs_stop_init:
            self._init_restored_stop(current_price, current_atr)

        if self.is_long:
            self.highest_price = max(self.highest_price, current_price)
            if not self.break_even_triggered and current_price - self.entry_price >= self.be_threshold:
                self.stop_loss = max(self.stop_loss, self.entry_price)
                self.break_even_triggered = True
            if self.break_even_triggered:
                self.stop_loss = max(self.stop_loss, self.highest_price - self.trailing_atr_mult * current_atr)
            hit = current_price <= self.stop_loss
        else:
            self.lowest_price = min(self.lowest_price, current_price)
            if not self.break_even_triggered and self.entry_price - current_price >= self.be_threshold:
                self.stop_loss = min(self.stop_loss, self.entry_price)
                self.break_even_triggered = True
            if self.break_even_triggered:
                self.stop_loss = min(self.stop_loss, self.lowest_price + self.trailing_atr_mult * current_atr)
            hit = current_price >= self.stop_loss

        if hit:
            pnl = (current_price - self.entry_price) if self.is_long else (self.entry_price - current_price)
            reason = "Trailing Stop" if pnl > 0 else ("Break Even" if self.break_even_triggered else "Stop Loss")
            self._exit(current_price, current_time, reason)

    # ---------------- 出場 ----------------
    def _exit(self, price, now, reason):
        if not self._set_position(0, price):
            self._notify(f"⚠️ 【{self.name}】平倉委託被拒絕，保留內部部位，請檢查連線！原因：{reason}")
            return
        direction = "Long" if self.is_long else "Short"
        pnl = (price - self.entry_price) if self.is_long else (self.entry_price - price)
        self.trades.append({
            'strategy': self.name, 'direction': direction,
            'entry_time': self.entry_time, 'exit_time': now,
            'entry_price': self.entry_price, 'exit_price': price,
            'pnl': pnl, 'reason': reason,
        })
        self.is_long = self.is_short = False
        self.bars_beyond_ma = 0
        if self._live() and self.current_db_trade_id != -1:
            log_trade_exit(trade_id=self.current_db_trade_id, exit_price=float(price),
                           exit_time=now, pnl_points=float(pnl), exit_reason=reason)
            self.current_db_trade_id = -1
        self._notify(f"💸 【{self.name}】{direction} 平倉\n原因：{reason}\n出場：{price}\n損益：{pnl:.1f} 點")
