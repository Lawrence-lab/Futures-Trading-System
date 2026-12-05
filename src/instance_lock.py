"""
單一實例鎖 (PostgreSQL advisory lock)

部署平台 (Railway 等) 在重新部署時，新舊容器可能會短暫同時運行。
若兩個交易程式同時在線，同一個訊號會下兩次單。

做法：程式啟動時先取得資料庫的 advisory lock 才登入券商與交易。
鎖綁定在這條資料庫連線上，舊實例結束 (連線關閉) 時自動釋放，新實例才會接手。
"""
import os
import time

import psycopg2

# 任意固定的 64-bit 整數，用來識別「期貨交易主程式」這把鎖
LOCK_ID = 7_246_001


class InstanceLock:
    def __init__(self, db_url=None, lock_id=LOCK_ID, connect=psycopg2.connect):
        self.db_url = db_url or os.environ.get("DATABASE_URL")
        self.lock_id = lock_id
        self._connect = connect
        self.conn = None

    def try_acquire(self) -> bool:
        """嘗試取得鎖一次，成功回傳 True 並保留連線。"""
        conn = None
        try:
            conn = self._connect(self.db_url)
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(%s);", (self.lock_id,))
                got = bool(cur.fetchone()[0])
            if got:
                self.conn = conn
                return True
            conn.close()
        except Exception as e:
            print(f"⚠️ [InstanceLock] 取得鎖時發生錯誤: {e}", flush=True)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return False

    def acquire(self, retry_seconds: float = 5.0, log_every: float = 60.0, sleep=time.sleep):
        """阻塞直到取得鎖。另一個實例仍在運行時會持續等待。"""
        waited = 0.0
        last_log = -log_every
        while not self.try_acquire():
            if waited - last_log >= log_every:
                print(f"⏳ [InstanceLock] 另一個交易實例仍持有鎖，等待中 (已等 {int(waited)} 秒)...", flush=True)
                last_log = waited
            sleep(retry_seconds)
            waited += retry_seconds
        print("🔒 [InstanceLock] 已取得單一實例鎖，開始交易流程。", flush=True)

    def is_held(self) -> bool:
        """
        檢查持鎖連線是否仍存活。session 層級的 advisory lock 只會在 unlock 或連線結束時釋放，
        本程式從不 unlock，所以「連線還活著」就等於「鎖還在」；連線斷了，鎖就已被資料庫釋放。
        """
        if self.conn is None or self.conn.closed:
            return False
        try:
            with self.conn.cursor() as cur:
                cur.execute("SELECT 1;")
                return cur.fetchone() is not None
        except Exception:
            return False

    def release(self):
        if self.conn is not None and not self.conn.closed:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None
