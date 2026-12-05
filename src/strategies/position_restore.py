"""
重啟後還原策略部位的共用工具。

問題背景：策略重啟時只從 virtual_positions 還原「有沒有部位」，進場價 / 停損都是 0，
導致空單在第一筆報價就被 `price >= stop_loss(0)` 平倉、多單立刻被視為獲利而啟動保本。

做法：
  1. 進場價優先取 trade_history 中最近一筆 Open 且方向一致的紀錄 (同時取回 trade_id，出場才能回寫)，
     其次用 virtual_positions.average_cost (進場時寫入的就是進場價)。
  2. 停損需要 ATR，建構子當下拿不到，所以標記 needs_stop_init，
     由策略在第一筆報價 / 第一根 K 棒時用當下 ATR 重設。
"""
import logging
from datetime import datetime

import pandas as pd
import pytz

TW_TZ = pytz.timezone('Asia/Taipei')


def to_naive_tw(ts):
    """把任何時間 (tz-aware / naive / str / Timestamp) 轉成台灣時間的 naive pd.Timestamp，避免 aware 與 naive 相減出錯。"""
    if ts is None:
        return None
    t = pd.to_datetime(ts)
    if t.tzinfo is not None:
        t = t.tz_convert(TW_TZ).tz_localize(None)
    return t


def load_restored_position(portfolio, strategy_name, contract_code, get_open_trade=None):
    """
    回傳 dict(position, entry_price, entry_time, trade_id)。
    position == 0 代表沒有部位；entry_price == 0 代表查不到進場價（呼叫端需用第一筆報價代替）。
    """
    empty = {'position': 0, 'entry_price': 0.0, 'entry_time': None, 'trade_id': -1}
    if not (portfolio and contract_code):
        return empty

    detail = None
    if hasattr(portfolio, 'get_virtual_position_detail'):
        detail = portfolio.get_virtual_position_detail(strategy_name, contract_code)
    if detail is None:
        pos = portfolio.get_virtual_position(strategy_name, contract_code)
        detail = {'position': pos, 'average_cost': 0.0, 'updated_at': None}

    position = int(detail.get('position') or 0)
    if position == 0:
        return empty

    result = {
        'position': position,
        'entry_price': float(detail.get('average_cost') or 0.0),
        'entry_time': detail.get('updated_at'),
        'trade_id': -1,
    }

    if get_open_trade is None:
        from src.db_logger import get_open_trade
    trade = None
    try:
        trade = get_open_trade(strategy_name)
    except Exception as e:
        logging.error(f"[{strategy_name}] 查詢未平倉交易失敗: {e}")

    expected_side = 'Buy' if position > 0 else 'Sell'
    if trade and trade.get('side') == expected_side:
        result['trade_id'] = trade.get('id', -1)
        if trade.get('entry_price'):
            result['entry_price'] = float(trade['entry_price'])
        if trade.get('entry_time') is not None:
            result['entry_time'] = trade['entry_time']

    result['entry_time'] = to_naive_tw(result['entry_time']) if result['entry_time'] is not None else None
    return result
