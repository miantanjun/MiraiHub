#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""星驰余额展示与单号签到（2026-12-14）。

两个现场问题，各自对应一组断言：

1. **余额变 -1/-1**：`sync_quota` 原来无条件把 `balance_remain/total` 写成
   -1（未知）再「查到了才覆盖」。站点会话一失效（refresh_token 是一次性的），
   每次定时刷新都会把上一次读到的 2498 抹成 -1，面板整列 `-1 / -1`。
   现在要求：查不到就沿用上一次；凭证里还留着的 `balance` 也算「上一次」。
2. **账号页没有签到按钮**：`XingChiAccountOps` 没有实现 `checkin_account`，
   通用分发 `_platform_checkin_account` 找不到入口 ⇒ `supported=False` ⇒
   前端把这个平台的签到按钮整个藏掉。现在要求：单号签到存在，且纯 key 号
   返回 `supported=True` + 明确原因（按钮要留着，只是点了会说为什么不行）。

运行：
  python -m pytest admin/platform/xingchi/tests/test_balance_and_checkin.py -q
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))
sys.path.insert(0, str(ROOT))

from admin.platform.xingchi.services import accounts as xa  # noqa: E402


class FakeAccount:
    """够 `public_view` / `apply_balance` / 签到入口用的最小账号对象。"""

    def __init__(self, *, aid=9, remain=-1, total=-1, auth=None,
                 status="active", uid="acc@qq.com"):
        self.id = aid
        self.platform = "xingchi"
        self.name = uid
        self.uid = uid
        self.domain = "cn"
        self.status = status
        self.balance_remain = remain
        self.balance_total = total
        self.auth_json = json.dumps(auth or {}, ensure_ascii=False)
        self.last_sync_at = datetime(2026, 12, 14, 8, 0)
        self.last_used_at = None


# ---------------------------------------------------------------------------
# 1. 余额展示
# ---------------------------------------------------------------------------
def test_public_view_falls_back_to_cached_balance():
    """DB 是 -1、凭证里还留着 2498 ⇒ 显示 2498 并标「缓存」，不是 -1。"""
    acc = FakeAccount(remain=-1, total=-1, auth={"balance": 2498.56})
    view = xa.public_view(acc)
    assert view["balance_remain"] == 2499
    assert view["balance_total"] == 2499
    assert view["balance_known"] is True
    assert view["balance_cached"] is True


def test_public_view_unknown_when_never_seen():
    """两边都没有值 ⇒ known=False，前端据此显示「—」而不是 -1。"""
    acc = FakeAccount(remain=-1, total=-1, auth={})
    view = xa.public_view(acc)
    assert view["balance_known"] is False
    assert view["balance_cached"] is False
    assert view["balance_remain"] == -1


def test_public_view_prefers_live_db_value():
    acc = FakeAccount(remain=2771, total=2771, auth={"balance": 2499})
    view = xa.public_view(acc)
    assert view["balance_remain"] == 2771
    assert view["balance_cached"] is False


def test_apply_balance_writes_both_copies():
    """一次真实读数要同时落 DB 与凭证缓存，否则两处会互相打架。"""
    acc = FakeAccount(remain=-1, total=-1, auth={"key": "sk-x"})
    assert xa.apply_balance(acc, 2471.4) == 2471
    assert (acc.balance_remain, acc.balance_total) == (2471, 2471)
    data = json.loads(acc.auth_json)
    assert data["balance"] == 2471.4
    assert data["key"] == "sk-x", "不能把无关凭证字段冲掉"


def test_apply_balance_rejects_garbage():
    acc = FakeAccount(remain=100, total=100, auth={})
    assert xa.apply_balance(acc, "不是数字") == -1
    assert acc.balance_remain == 100, "非法值不能把已有余额改坏"


def test_sync_quota_keeps_previous_balance_on_failure(monkeypatch):
    """会话失效（refresh 401）时不能把已知余额抹成 -1。"""
    acc = FakeAccount(remain=2499, total=2499,
                      auth={"key": "sk-x", "refresh_token": "rt-dead"})

    class FakeClient:
        @staticmethod
        def fetch_catalog(token, account_id=None):
            return [{"slug": "gpt-6.3-astra"}]

        class UpstreamError(Exception):
            pass

    def boom(_account):
        raise RuntimeError("refresh 失败 401")

    from admin.platform.xingchi.services import site as site_mod
    monkeypatch.setattr(xa, "client", FakeClient)
    monkeypatch.setattr(site_mod, "refresh_balance_only", boom)

    class FakeDb:
        def commit(self):
            pass

    out = xa.sync_quota(FakeDb(), acc)
    assert out["remain"] == 2499
    assert acc.balance_remain == 2499, "余额被会话失效连带抹成 -1 了"


# ---------------------------------------------------------------------------
# 2. 单号签到入口
# ---------------------------------------------------------------------------
def test_account_ops_has_checkin_account():
    """平台契约必须有 `checkin_account`，否则前端不显示签到按钮。"""
    from admin.platform.xingchi.platform_gateway import XingChiAccountOps

    assert callable(getattr(XingChiAccountOps, "checkin_account", None))


def test_checkin_without_site_account_is_supported_but_explained():
    """纯 key 号：supported 必须是 True（按钮要留着），原因要说清楚。"""
    from admin.platform.xingchi.platform_gateway import XingChiAccountOps

    acc = FakeAccount(auth={"key": "sk-x"})
    out = XingChiAccountOps().checkin_account(db=None, account=acc)
    assert out["ok"] is False
    assert out["supported"] is True
    assert "API Key" in out["reason"]
