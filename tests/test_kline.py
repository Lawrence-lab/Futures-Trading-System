
import unittest
from datetime import datetime, timedelta
from src.processors.kline_maker import KLineMaker, Bar

class TestKLineMaker(unittest.TestCase):
    def setUp(self):
        # 測試內容是 5 分K (10:00~10:04:59 同一根)，原本用預設的 1 分K 導致測試一直失敗
        self.maker = KLineMaker(timeframe=5)

    def test_single_bar_update(self):
        # 模擬同一 5 分鐘內的 tick
        # 時間 10:00:00 -> 屬於 10:00 bar
        t1 = datetime(2023, 10, 27, 10, 0, 0)
        tick1 = {'datetime': t1, 'close': 100, 'volume': 1}
        self.maker.update_with_tick(tick1)
        
        self.assertIsNotNone(self.maker.current_bar)
        self.assertEqual(self.maker.current_bar.time, datetime(2023, 10, 27, 10, 0, 0))
        self.assertEqual(self.maker.current_bar.open, 100)
        
        # 時間 10:04:59 -> 仍屬於 10:00 bar
        t2 = datetime(2023, 10, 27, 10, 4, 59)
        tick2 = {'datetime': t2, 'close': 105, 'volume': 2}
        self.maker.update_with_tick(tick2)
        
        self.assertEqual(self.maker.current_bar.time, datetime(2023, 10, 27, 10, 0, 0))
        self.assertEqual(self.maker.current_bar.high, 105)
        self.assertEqual(self.maker.current_bar.volume, 3) # 1+2

    def test_new_bar_creation(self):
        # 第一根 K 線 (10:00)
        t1 = datetime(2023, 10, 27, 10, 0, 0)
        self.maker.update_with_tick({'datetime': t1, 'close': 100, 'volume': 1})
        
        # 相同 bar (10:04:59)
        t2 = datetime(2023, 10, 27, 10, 4, 59)
        self.maker.update_with_tick({'datetime': t2, 'close': 101, 'volume': 1})
        
        # 第二根 K 線 (10:05) -> 觸發切換
        t3 = datetime(2023, 10, 27, 10, 5, 0)
        self.maker.update_with_tick({'datetime': t3, 'close': 102, 'volume': 5})
        
        # 確認第一根 bar 已進入 deque
        self.assertEqual(len(self.maker.bars), 1)
        bar0 = self.maker.bars[0]
        self.assertEqual(bar0.time, datetime(2023, 10, 27, 10, 0, 0))
        self.assertEqual(bar0.close, 101)
        
        # 確認當前 bar 是新的 10:05
        self.assertEqual(self.maker.current_bar.time, datetime(2023, 10, 27, 10, 5, 0))
        self.assertEqual(self.maker.current_bar.open, 102)
        self.assertEqual(self.maker.current_bar.volume, 5)

class TestKLineMakerHigherTimeframes(unittest.TestCase):
    def _feed(self, maker, times):
        completed = []
        for i, t in enumerate(times):
            if maker.update_with_tick({'datetime': t, 'close': 100 + i, 'volume': 1}):
                completed.append(t)
        return completed

    def test_daily_bars_do_not_split_by_hour(self):
        # 回歸測試：過去 timeframe=1440 走 >=60 分支，每小時就產生一根「日K」
        maker = KLineMaker(timeframe=1440)
        day = [datetime(2026, 12, 7, h, 0) for h in (9, 10, 11, 12, 13)] + [datetime(2026, 12, 7, 15, 0), datetime(2026, 12, 7, 23, 0)]
        self.assertEqual(self._feed(maker, day), [])
        self.assertEqual(maker.current_bar.time, datetime(2026, 12, 7))

        # 跨過午夜才完成一根日K
        self.assertEqual(self._feed(maker, [datetime(2026, 12, 8, 0, 1)]), [datetime(2026, 12, 8, 0, 1)])
        self.assertEqual(len(maker.bars), 1)
        self.assertEqual(maker.bars[0].time, datetime(2026, 12, 7))
        self.assertEqual(maker.bars[0].close, 100 + len(day) - 1)

    def test_hourly_bars_unchanged(self):
        maker = KLineMaker(timeframe=60)
        done = self._feed(maker, [datetime(2026, 12, 7, 9, 0), datetime(2026, 12, 7, 9, 59), datetime(2026, 12, 7, 10, 0)])
        self.assertEqual(len(done), 1)
        self.assertEqual(maker.bars[0].time, datetime(2026, 12, 7, 9, 0))

    def test_multi_hour_bars(self):
        maker = KLineMaker(timeframe=120)
        self._feed(maker, [datetime(2026, 12, 7, 9, 30)])
        self.assertEqual(maker.current_bar.time, datetime(2026, 12, 7, 8, 0))


if __name__ == '__main__':
    unittest.main()
