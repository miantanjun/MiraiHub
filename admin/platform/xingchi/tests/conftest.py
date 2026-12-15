# -*- coding: utf-8 -*-
"""星驰测试的全局隔离。

`import_record` 落库后会把余额补刷丢到后台线程（`shared.schedule_import_refresh`）。
那个线程**自己** `from admin.db import SessionLocal`，拿的是真实库会话 ——
测试里的 monkeypatch 在后台线程启动时已经撤销，于是测试造的自增 id 会被拿去
刷新 live 库同 id 的账号（2026-12-15 实测：test_contract 的 FakeAccount.id=1
通过 `USER_INACTIVE` 分支把 live #1 写上了 ban_kind）。

这里在每个星驰用例里把补刷入口置为 no-op，保证测试绝不向真实库写任何东西。
测试需要验证补刷排队的，自己在用例里显式 patch 回来。
"""
from __future__ import annotations

import pytest

from admin.platform import shared


@pytest.fixture(autouse=True)
def _never_schedule_live_import_refresh(monkeypatch):
    monkeypatch.setattr(shared, "schedule_import_refresh", lambda *a, **k: 0)
