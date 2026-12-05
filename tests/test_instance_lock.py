"""單一實例鎖測試：用假的資料庫模擬 advisory lock，確保同時只有一個實例能取得。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.instance_lock import InstanceLock


class FakeServer:
    """模擬 PostgreSQL：advisory lock 綁定在連線 (session) 上，連線關閉即釋放。"""
    def __init__(self):
        self.holder = None
        self.fail_connect = False


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.result = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        server = self.conn.server
        if "pg_try_advisory_lock" in sql:
            if server.holder is None or server.holder.closed:
                server.holder = self.conn
                self.result = (True,)
            else:
                self.result = (server.holder is self.conn,)
        elif sql.strip().startswith("SELECT 1"):
            if self.conn.closed:
                raise RuntimeError("connection closed")
            self.result = (1,)

    def fetchone(self):
        return self.result


class FakeConn:
    def __init__(self, server):
        self.server = server
        self.closed = False
        self.autocommit = False

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True


def make_connect(server):
    def connect(url):
        if server.fail_connect:
            raise RuntimeError("db down")
        return FakeConn(server)
    return connect


def test_only_one_instance_gets_the_lock():
    server = FakeServer()
    a = InstanceLock("db", connect=make_connect(server))
    b = InstanceLock("db", connect=make_connect(server))
    assert a.try_acquire() is True
    assert b.try_acquire() is False
    assert a.is_held() and not b.is_held()


def test_new_instance_takes_over_after_old_releases():
    server = FakeServer()
    old = InstanceLock("db", connect=make_connect(server))
    new = InstanceLock("db", connect=make_connect(server))
    assert old.try_acquire()

    sleeps = []

    def fake_sleep(sec):
        sleeps.append(sec)
        if len(sleeps) == 3:      # 舊實例在第 3 次等待時收到 SIGTERM 結束
            old.release()

    new.acquire(retry_seconds=5, sleep=fake_sleep)
    assert new.is_held()
    assert len(sleeps) == 3


def test_lost_connection_means_lock_not_held():
    server = FakeServer()
    a = InstanceLock("db", connect=make_connect(server))
    assert a.try_acquire()
    a.conn.close()                # 模擬資料庫連線中斷
    assert a.is_held() is False


def test_connect_error_returns_false_instead_of_raising():
    server = FakeServer()
    server.fail_connect = True
    assert InstanceLock("db", connect=make_connect(server)).try_acquire() is False
