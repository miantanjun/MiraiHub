# -*- coding: utf-8 -*-
"""星驰边封边蹬 / 真封号识别 / 并发设置 离线测试（不触网、不碰 live DB）。

    .venv/Scripts/python.exe -m pytest admin/platform/xingchi/tests/test_autofill.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent.parent.parent))

import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import admin.db as admin_db  # noqa: E402
from admin.models import Account, SystemSetting  # noqa: E402
from admin.platform.xingchi.core import client  # noqa: E402
from admin.platform.xingchi.routers import accounts as rx  # noqa: E402
from admin.platform.xingchi.services import accounts as xa  # noqa: E402


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    admin_db.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = Session()
    # 被测函数会自己 SessionLocal() 并 close() 它拿到的 session；测试里
    # 必须每次给**新** session（共享同一个 StaticPool 库），不能把 fixture
    # 的 session 交出去被 close。
    session.test_factory = Session
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _patch_session(monkeypatch, db):
    factory = db.test_factory
    monkeypatch.setattr(admin_db, "SessionLocal", factory)
    monkeypatch.setattr(rx, "SessionLocal", factory)


def _mk(db, uid="u1", key="sk-test-1234567890", **kw):
    acc = Account(platform=xa.PLATFORM, uid=uid, name=uid, status="active",
                  domain="cn",
                  auth_json=json.dumps({"key": key}, ensure_ascii=False), **kw)
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return acc


# ---------------------------------------------------------------------------
# 真封号识别
# ---------------------------------------------------------------------------
def _exc(message="", *, detail="", code=None, payload=None):
    return client.UpstreamError(message, status=401, kind="auth", code=code,
                                payload=payload, detail=detail)


def test_user_inactive_error_recognizes_site_payload():
    exc = _exc("星驰拒绝了这份 API Key（HTTP 401）",
               detail='{"code":"USER_INACTIVE","message":"User account is not active"}')
    assert xa.is_user_inactive_error(exc) is True
    assert xa.is_user_inactive_error('{"code": "user_inactive"}') is True
    assert xa.is_user_inactive_error("User account is not active") is True


def test_generic_auth_error_is_not_ban():
    exc = _exc("星驰拒绝了这份 API Key（HTTP 401）",
               detail='{"error":{"message":"Invalid API Key"}}')
    assert xa.is_user_inactive_error(exc) is False
    assert xa.is_user_inactive_error("API Key 无效或已过期") is False
    assert xa.is_user_inactive_error("星驰模型目录读取失败（HTTP 500）") is False
    assert xa.is_user_inactive_error(None) is False


def test_sync_quota_marks_ban_immediately(db):
    acc = _mk(db, uid="ban1", key="sk-ban-000000")
    calls = {}

    def fake_fetch(token, *, account_id=None):
        raise _exc("星驰拒绝了这份 API Key（HTTP 401）",
                   detail='{"code":"USER_INACTIVE","message":"User account is not active"}')

    old = xa.client.fetch_catalog
    xa.client.fetch_catalog = fake_fetch
    try:
        result = xa.sync_quota(db, acc)
    finally:
        xa.client.fetch_catalog = old
    assert result["ok"] is False and result.get("banned") is True
    db.refresh(acc)
    assert acc.status == "disabled"
    assert acc.ban_kind == xa.BAN_KIND_USER_INACTIVE
    assert acc.ban_at is not None
    assert "USER_INACTIVE" in acc.ban_reason or "not active" in acc.ban_reason
    assert json.loads(acc.auth_json)["site_status"] == "banned"


def test_sync_quota_plain_401_does_not_ban(db):
    acc = _mk(db, uid="plain1", key="sk-plain-000000")

    def fake_fetch(token, *, account_id=None):
        raise _exc("星驰拒绝了这份 API Key（HTTP 401）",
                   detail='{"error":{"message":"Invalid API Key"}}')

    old = xa.client.fetch_catalog
    xa.client.fetch_catalog = fake_fetch
    try:
        result = xa.sync_quota(db, acc)
    finally:
        xa.client.fetch_catalog = old
    assert result["ok"] is False and not result.get("banned")
    db.refresh(acc)
    assert acc.status == "active"
    assert acc.ban_kind == ""


def test_public_view_exposes_ban_evidence(db):
    acc = _mk(db, uid="view1", key="sk-view-000000")
    xa.mark_site_banned(db, acc, detail="USER_INACTIVE reason")
    view = xa.public_view(acc)
    assert view["status"] == "disabled"
    assert view["ban_kind"] == xa.BAN_KIND_USER_INACTIVE
    assert view["ban_at"] and view["ban_reason"]
    assert view["site_status"] == "banned"


def test_reimport_clears_ban_markers(db):
    rec = {"key": "sk-reimport-000000", "uid": "re1", "name": "re1"}
    acc, created = xa.import_record(db, rec)
    assert created and acc.status == "active"
    xa.mark_site_banned(db, acc, detail="USER_INACTIVE")
    assert acc.status == "disabled"
    acc2, created2 = xa.import_record(db, rec)
    assert not created2 and acc2.status == "active"
    assert acc2.ban_kind == ""
    assert acc2.ban_at is None and acc2.ban_reason == ""
    assert json.loads(acc2.auth_json).get("site_status") is None


# ---------------------------------------------------------------------------
# 边封边蹬配置
# ---------------------------------------------------------------------------
def test_autofill_config_defaults_and_clamp(db):
    cfg = xa.get_autofill_config(db)
    assert cfg["enabled"] is False
    assert cfg["target"] == 10 and cfg["cleanup_mode"] == "disable"
    cfg = xa.set_autofill_config(db, {"enabled": True, "target": 999999,
                                      "max_per_round": 0, "cleanup_mode": "DROP",
                                      "min_interval_s": -5})
    assert cfg["enabled"] is True
    assert cfg["target"] == 200
    assert cfg["max_per_round"] == 1
    assert cfg["cleanup_mode"] == "disable"
    assert cfg["min_interval_s"] == 0
    row = db.query(SystemSetting).filter_by(key=xa.AUTOFILL_SETTING_KEY).one()
    assert json.loads(row.value)["target"] == 200


def test_autofill_config_partial_patch(db):
    xa.set_autofill_config(db, {"enabled": True, "target": 5})
    cfg = xa.set_autofill_config(db, {"max_per_round": 3})
    assert cfg["enabled"] is True and cfg["target"] == 5
    assert cfg["max_per_round"] == 3


# ---------------------------------------------------------------------------
# 探活 / 清理
# ---------------------------------------------------------------------------
def test_probe_usability_classifies(db):
    a = _mk(db, uid="ok1", key="sk-ok-000000")
    b = _mk(db, uid="ban2", key="sk-ban-222222")
    c = _mk(db, uid="nokey", key="")
    d = _mk(db, uid="err1", key="sk-err-000000")

    def fake_fetch(token, *, account_id=None):
        if token == "sk-ban-222222":
            raise _exc("星驰拒绝了这份 API Key（HTTP 401）",
                       detail='{"code":"USER_INACTIVE"}')
        if token == "sk-err-000000":
            raise _exc("星驰模型目录读取失败（HTTP 500）", detail="boom")
        return [{"slug": "m1"}]

    old = client.fetch_catalog
    client.fetch_catalog = fake_fetch
    try:
        out = xa.probe_usability(db)
    finally:
        client.fetch_catalog = old
    assert out["total"] == 4 and out["usable"] == 1
    assert out["inactive"] == 1 and out["inactive_ids"] == [b.id]
    assert out["no_key_ids"] == [c.id]
    assert out["details"]["ok"] == 1 and out["details"]["inactive"] == 1


def test_cleanup_disable_and_delete(db):
    a = _mk(db, uid="c1", key="sk-c1-000000")
    b = _mk(db, uid="c2", key="sk-c2-000000")
    out = xa.cleanup_inactive_accounts(db, [a.id, b.id], mode="disable")
    assert out["disabled"] == 2 and out["deleted"] == 0
    db.refresh(a)
    assert a.status == "disabled" and a.ban_kind == xa.BAN_KIND_USER_INACTIVE
    assert json.loads(a.auth_json)["site_status"] == "banned"

    out2 = xa.cleanup_inactive_accounts(db, [b.id], mode="delete")
    assert out2["deleted"] == 1
    assert db.get(Account, b.id) is None
    assert db.get(Account, a.id) is not None


def test_usable_excludes_disabled_and_banned(db):
    a = _mk(db, uid="u-ok", key="sk-u-ok-000000")
    b = _mk(db, uid="u-ban", key="sk-u-ban-000000")
    xa.mark_site_banned(db, b, detail="USER_INACTIVE")
    ids = {x.id for x in xa.usable(db)}
    assert a.id in ids and b.id not in ids


# ---------------------------------------------------------------------------
# 并发配置
# ---------------------------------------------------------------------------
def test_concurrency_set_syncs_accounts_and_inherits(db, monkeypatch):
    a = _mk(db, uid="cc1", key="sk-cc1-000000")
    b = _mk(db, uid="cc2", key="sk-cc2-000000")

    _patch_session(monkeypatch, db)
    monkeypatch.setattr(xa, "_CONCURRENCY_LOCK", xa.threading.RLock())
    monkeypatch.delenv(xa.XINGCHI_ACCOUNT_INFLIGHT, raising=False)
    receipt = xa.set_configured_concurrency(db, account_inflight=9)
    assert receipt["account_inflight"] == 9
    db.refresh(a)
    db.refresh(b)
    assert a.max_in_flight == 9 and b.max_in_flight == 9

    # 新号自动继承
    c, _ = xa.import_record(db, {"key": "sk-new-000000", "uid": "new1"})
    assert c.max_in_flight == 9

    # 单号覆盖
    xa.set_account_inflight(db, a, 2)
    assert a.max_in_flight == 2
    xa.set_account_inflight(db, a, None)
    assert a.max_in_flight == 9

    # 新号在 API 层能读到环境变量覆盖
    monkeypatch.setenv(xa.XINGCHI_ACCOUNT_INFLIGHT, "7")
    d, _ = xa.import_record(db, {"key": "sk-new2-000000", "uid": "new2"})
    assert d.max_in_flight == 7


def test_concurrency_validation(db):
    with pytest.raises(ValueError):
        xa.set_configured_concurrency(db)
    with pytest.raises(ValueError):
        xa.set_configured_concurrency(db, account_inflight=0)
    with pytest.raises(ValueError):
        xa.set_configured_concurrency(db, account_inflight=51)
    with pytest.raises(ValidationError):
        rx.ConcurrencyBody()
    with pytest.raises(ValidationError):
        rx.ConcurrencyBody(account_inflight=None)
    with pytest.raises(ValidationError):
        rx.AutofillBody(target=0)
    body = rx.ConcurrencyBody(account_inflight=9)
    assert body.account_inflight == 9


# ---------------------------------------------------------------------------
# 路由 / runner 注册 / _run_autofill 流程（mock）
# ---------------------------------------------------------------------------
def test_routes_registered():
    paths = {(getattr(r, "path", ""), tuple(sorted(getattr(r, "methods", []) or [])))
             for r in rx.router.routes}
    assert ("/api/xingchi/autofill", ("GET",)) in paths
    assert ("/api/xingchi/autofill", ("PUT",)) in paths
    assert ("/api/xingchi/autofill/run", ("POST",)) in paths
    assert ("/api/xingchi/concurrency", ("GET",)) in paths
    assert ("/api/xingchi/concurrency", ("PUT",)) in paths
    assert ("/api/xingchi/accounts/{account_id}/concurrency", ("PUT",)) in paths
    assert ("/api/xingchi/jobs/running", ("GET",)) in paths
    assert ("/api/xingchi/diagnose-bans", ("POST",)) in paths
    assert ("/api/xingchi/purge-banned", ("POST",)) in paths


def test_task_runners_include_autofill():
    from admin.platform.xingchi import _task_runners

    runners = _task_runners()
    assert "xingchi_autofill" in runners
    assert runners["xingchi_autofill"] is rx._run_autofill


def test_run_autofill_disabled(db, monkeypatch):
    _patch_session(monkeypatch, db)
    out = rx._run_autofill()
    assert out["skipped"] == "disabled"


def test_run_autofill_cleans_and_registers(db, monkeypatch):
    a = _mk(db, uid="af-ok", key="sk-af-ok-000000")
    b = _mk(db, uid="af-ban", key="sk-af-ban-000000")
    xa.set_autofill_config(db, {"enabled": True, "target": 3,
                                "max_per_round": 2, "min_interval_s": 0})
    _patch_session(monkeypatch, db)

    def fake_probe(d, **kw):
        active = [x for x in xa.accounts_for(d) if x.status == "active"]
        inactive = [x.id for x in active if x.uid == "af-ban"]
        return {"total": len(active), "usable": len(active) - len(inactive) - 1,
                "inactive": len(inactive), "details": {"ok": 0},
                "inactive_ids": inactive, "no_key_ids": []}

    monkeypatch.setattr(xa, "probe_usability", fake_probe)
    calls = {}

    def fake_register(job, body):
        calls["count"] = body.count
        calls["provision"] = body.provision
        return {"ok": body.count, "failed": 0, "total": body.count}

    monkeypatch.setattr(rx, "_register_worker", fake_register)
    out = rx._run_autofill()
    db.refresh(b)
    assert b.status == "disabled" and b.ban_kind == xa.BAN_KIND_USER_INACTIVE
    assert calls == {"count": 2, "provision": True}
    assert out["requested"] == 2 and out["created"]["ok"] == 2


def test_run_autofill_throttled(db, monkeypatch):
    _mk(db, uid="af1", key="sk-af1-000000")
    xa.set_autofill_config(db, {"enabled": True, "target": 5,
                                "max_per_round": 2, "min_interval_s": 300})
    _patch_session(monkeypatch, db)
    monkeypatch.setattr(xa, "probe_usability", lambda d, **kw: {
        "total": 1, "usable": 1, "inactive": 0, "details": {"ok": 1},
        "inactive_ids": [], "no_key_ids": []})
    xa.touch_autofill_register_at(db)
    called = []
    monkeypatch.setattr(rx, "_register_worker", lambda job, body: called.append(1))
    out = rx._run_autofill()
    assert out["skipped"] == "throttled" and not called
    assert out["retry_in_s"] > 0


def test_run_autofill_enough(db, monkeypatch):
    _mk(db, uid="af2", key="sk-af2-000000")
    xa.set_autofill_config(db, {"enabled": True, "target": 1})
    _patch_session(monkeypatch, db)
    monkeypatch.setattr(xa, "probe_usability", lambda d, **kw: {
        "total": 1, "usable": 5, "inactive": 0, "details": {"ok": 5},
        "inactive_ids": [], "no_key_ids": []})
    out = rx._run_autofill()
    assert out["skipped"] == "enough"


def test_autofill_get_put_roundtrip(db, monkeypatch):
    _patch_session(monkeypatch, db)
    monkeypatch.setattr(xa, "usable", lambda d: list(xa.accounts_for(d)))
    out = rx.autofill_put(rx.AutofillBody(enabled=True, target=4))
    assert out["ok"] and out["config"]["enabled"] and out["config"]["target"] == 4
    got = rx.autofill_get(probe=False)
    assert got["config"]["target"] == 4 and got["usable_db"] == 0
    assert got["task"] == "xingchi_autofill"
    got2 = rx.autofill_get(probe=True)  # 空池不触网
    assert got2["probe"]["total"] == 0


def test_gateway_note_failure_marks_ban(db, monkeypatch):
    from admin.platform.xingchi import gateway as gw
    from admin.platform.xingchi.core.endpoints import PUBLIC

    acc = _mk(db, uid="gw1", key="sk-gw-000000")
    noted = []
    monkeypatch.setattr(gw.shared, "note_failure",
                        lambda *a, **k: noted.append(1))
    exc = _exc("星驰拒绝了这份 API Key（HTTP 401）",
               detail='{"code":"USER_INACTIVE","message":"User account is not active"}')
    gw._note_failure(db, acc, exc, "gpt-6.3-astra")
    db.refresh(acc)
    assert acc.status == "disabled"
    assert acc.ban_kind == xa.BAN_KIND_USER_INACTIVE
    assert noted == []

    # 普通 401 仍走原 note_failure，不封号
    acc2 = _mk(db, uid="gw2", key="sk-gw2-000000")
    exc2 = _exc("星驰拒绝了这份 API Key（HTTP 401）",
                detail='{"error":{"message":"Invalid API Key"}}')
    gw._note_failure(db, acc2, exc2, "gpt-6.3-astra")
    db.refresh(acc2)
    assert acc2.status == "active" and acc2.ban_kind == ""
    assert noted == [1]


def test_client_error_keeps_top_level_user_inactive_code():
    exc = client._gateway_error(
        401, '{"code":"USER_INACTIVE","message":"User account is not active"}',
        "xingchi#1")
    assert exc.code == "USER_INACTIVE"
    assert "站点禁用" in exc.message
    assert xa.is_user_inactive_error(exc) is True

    plain = client._gateway_error(401, '{"error":{"message":"Invalid API Key"}}',
                                  "xingchi#1")
    assert xa.is_user_inactive_error(plain) is False


def test_site_diagnose_bans_marks_fields(db, monkeypatch):
    from admin.platform.xingchi.services import site as xs

    data = {"key": "sk-diag", "access_token": "at-1"}
    acc = Account(platform=xa.PLATFORM, uid="diag1", name="diag1",
                  status="active", domain="cn",
                  auth_json=json.dumps(data, ensure_ascii=False))
    db.add(acc)
    db.commit()
    db.refresh(acc)
    calls = {"n": 0}

    def fake_req(path, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return 401, {"code": "USER_INACTIVE",
                         "message": "User account is not active"}
        return 200, {"code": 0, "data": {"status": "active"}}

    monkeypatch.setattr(xs, "_req", fake_req)
    out = xs.diagnose_bans([acc], db)
    db.refresh(acc)
    assert out["banned"] == [{"id": acc.id, "email": "diag1"}]
    assert acc.status == "disabled"
    assert acc.ban_kind == xa.BAN_KIND_USER_INACTIVE
    assert acc.ban_at is not None and acc.ban_reason
    assert json.loads(acc.auth_json)["site_status"] == "banned"


def test_gateway_ban_is_not_retried_in_attempt(db, monkeypatch):
    """非流式换号循环：真封号号被停用并排除，换下一个号；普通 401 不封号。"""
    from admin.platform.xingchi import gateway as gw
    from admin.platform.xingchi.core import client as xc

    banned = _mk(db, uid="try-ban", key="sk-try-ban-000000")
    good = _mk(db, uid="try-good", key="sk-try-good-000000")
    picks = []
    monkeypatch.setattr(gw, "_select_for_model",
                        lambda db_, req, key, model, exclude, sticky: (
                            picks.append(1) or (banned if len(picks) == 1 else good)))
    monkeypatch.setattr(gw.shared, "lease", lambda acc: True)
    monkeypatch.setattr(gw.shared, "release", lambda acc: None)
    monkeypatch.setattr(gw.shared, "note_success", lambda acc: None)
    monkeypatch.setattr(gw.shared, "note_failure",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not note_failure")))
    monkeypatch.setattr(gw, "_bind_sticky", lambda *a, **k: None)

    def fake_responses(token, body, *, account_id=None):
        if token == "sk-try-ban-000000":
            raise client._gateway_error(
                401, '{"code":"USER_INACTIVE","message":"User account is not active"}',
                "xingchi#1")
        return {"id": "resp_ok"}

    monkeypatch.setattr(xc, "request_responses", fake_responses)
    monkeypatch.setattr(gw.xingchi_accounts, "mark_site_banned", xa.mark_site_banned)
    monkeypatch.setattr(gw, "xingchi_accounts", xa)
    result, acct, _started = gw._attempt(
        db, None, None, {"model": "gpt-6.3-astra"}, "", "")
    db.refresh(banned)
    assert result == {"id": "resp_ok"} and acct.id == good.id
    assert banned.status == "disabled"
    assert banned.ban_kind == xa.BAN_KIND_USER_INACTIVE
    assert len(picks) == 2
