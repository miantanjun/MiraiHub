"""手机号登录换凭证：发起 / 发码 / 校验换凭证 / 入账号池。

设计要点
--------
这是「把 WorkBuddy 手机号验证登录 + 全自动 auth 授权」暴露成 API 的薄路由层，
真正的协议实现在 `admin.wb_login`（纯 HTTP、不依赖客户端）。

为什么单独一个路由文件而不是塞进 `accounts.py`：
`accounts.py` 已经 700+ 行，且职责是「账号的增删改查」；登录是一条**有状态的
多步交互**（会话、发码、限流），放一起会让两边都难以阅读。

两组端点、两种鉴权
------------------
* `router`（`/api/login/*`）—— **管理端**，要求 `X-Admin-Token`。
* `public_router`（`/api/join/*`）—— **自助端**，给「发给朋友」用，不要求后台
  口令，改用邀请码鉴权（未配置邀请码则整个入口关闭）。

两条路径共用 `_verify_and_store`，因此**对「什么算合法凭证」的判定完全一致**，
不会出现「公开端宽松一点」这种后门。

凭证入库前的两道校验
--------------------
`validate_credential`（结构）+ `probe_credential_live`（上游真实调用）。
**不通过的一律拒收**，不会写进账号池。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin import sms_budget
from admin import wb_login
from admin.config import settings
from admin.db import get_db
from admin import join_invite
from admin.models import Account
from admin.ratelimit import client_ip_from_request
from admin.security import clean_display_name, require_admin

_logger = logging.getLogger("admin.wb_login_router")

router = APIRouter(prefix="/api/login", tags=["login"])
#: 自助注册用的公开路由（不需要后台登录态、也不需要邀请码）。

#: 同一手机号两次发码的最小间隔（秒）。`SMS_MOBILE_INTERVAL` 的默认值。
SMS_MIN_INTERVAL = 60
#: 单个 IP 每小时最多发码次数。`SMS_MAX_PER_HOUR` 的默认值。
SMS_MAX_PER_HOUR = 10

#: 发码预算表。**故意暴露这两个 dict**：自测脚本 `clear()` 即清空预算，
#: 与 `admin.sms_budget` 内部是同一份存储，不会出现两套账。
_sms_log = sms_budget.ip_hits
_sms_mobile_last = sms_budget.mobile_last


def _check_sms_quota(ip: str, mobile: str = "") -> None:
    """发码节流。超限直接 429。

    四层互不牵连：号码 60 秒 / 该 IP 每小时 10 次 / 失败冷却（只冷触发它的
    那个号码）/ 全出口令牌桶。**一个人卡住不会让其他人发不出去**，阈值与
    实现见 `admin.sms_budget`。

    2026-12-02 之前这里是三个进程级全局变量（`_sms_exit_last` /
    `_sms_exit_blocked_until` / `_sms_exit_hits`）：任何人发码成功或失败都会
    把整个公开注册入口对所有人静默 60~300 秒。报障「群里一个人卡住，其他人
    全接不了码」就是这三行造成的，不是上游限制。
    """
    sms_budget.check(ip, mobile)


class StartOut(BaseModel):
    sid: str
    auth_url: str


class SendIn(BaseModel):
    sid: str
    mobile: str
    country_code: str = "86"


class VerifyIn(BaseModel):
    sid: str
    code: str
    account_id: Optional[int] = None
    #: 是否在拿不到有效凭证时仍写入（**始终为 False** —— 保留字段只为让前端显式表态）
    force: bool = False


class SelectAccountIn(BaseModel):
    """多账号选择：`index` 是 `/verify` 返回的 `accounts[].index`。

    刻意**不用** OneID 的 account_id：那是内部标识，公开入口更不该出现。
    """

    sid: str
    index: int


def _fail(e: wb_login.WbLoginError, status: int = 400) -> HTTPException:
    detail = {"message": e.message, "step": e.step}
    # reason 透给前端做流程判断（如 need_captcha -> 自动切官方页面接力）
    if e.reason:
        detail["reason"] = e.reason
    return HTTPException(status_code=status, detail=detail)


def _clean_nick(v) -> str:
    """归一化昵称：把缺失值（null / none / undefined / 空串）统统当作「没有」。

    为什么需要：腾讯侧账号没有昵称时，凭证里存的**不是空串**而是字面量
    `"null"`（本机真实凭证就是这样）。若直接拿去当号池显示名，
    后台会满屏都是叫「null」的账号 —— 既难看又分不清谁是谁。

    另外这里还负责**去毒**：昵称是提交者自己可控的（改个 WorkBuddy 昵称就行），
    而它会进后台账号行。历史上原样入库导致 stored XSS（偷 wb_admin_token）。
    现在统一走 clean_display_name，HTML/JS 元字符一律剔除。
    """
    return clean_display_name(v)


def _verify_and_store(sess, code: str, db: Session, account_id: Optional[int] = None) -> dict:
    """登录收尾的**唯一**实现：校验验证码 → 换凭证 → 双重校验 → 入池去重。

    管理端与公开自助端都走这里，**刻意不各写一份**：
    两条路径对「什么算合法凭证」的判定必须完全一致 —— 否则公开端一旦放宽，
    就等于给号池开了一个后门，而这种不一致极难在 review 里发现。

    返回一份内部结构，由调用方决定回显多少（公开端会抹掉 uid / 账号 id）。

    ⚠️ 一个手机号可能同时挂着个人号与企业号。此时**不入库**，返回
    `{"needs_choice": True, "accounts": [...]}`，由前端弹框让用户选，
    再用 `wb_login.select_account()` 走完（见 `/select`）。
    """
    try:
        result = wb_login.verify_sms(sess, code)
    except wb_login.WbLoginError as e:
        raise _fail(e, 502)
    if result.get("needs_choice"):
        return {"needs_choice": True, "accounts": result.get("accounts") or []}
    return _store_login_result(sess, result, db, account_id=account_id)


def _select_and_store(sess, index: int, db: Session, account_id: Optional[int] = None) -> dict:
    """用户在弹框里选好账号之后的收尾（与 `_verify_and_store` 同一套入库逻辑）。"""
    try:
        result = wb_login.select_account(sess, int(index))
    except wb_login.WbLoginError as e:
        raise _fail(e, 502)
    return _store_login_result(sess, result, db, account_id=account_id)


def _store_login_result(sess, result: dict, db: Session, account_id: Optional[int] = None) -> dict:
    out = _store_verified_credential(result["credential"], result["meta"] or {}, db,
                                     account_id=account_id)
    out["invitation"] = wb_login.try_bind_invitation(sess, result["credential"])
    return out


def _store_verified_credential(credential: str, meta: dict, db: Session, account_id: Optional[int] = None) -> dict:
    """凭证的**双重校验 + 入库去重**。

    「官方页面接力」路径也走这里 —— 无论凭证是服务端代跑出来的，
    还是用户自己在官方页面上登录换来的，入库前的把关完全一致。
    """
    # ---- 第一道：结构校验（拦截一切非凭证） ----
    check = wb_login.validate_credential(credential)
    if not check.ok:
        raise HTTPException(status_code=400, detail={
            "message": f"凭证格式校验未通过：{check.reason}", "step": "validate"})

    # ---- 第二道：**真实上游**验证（拦伪造 / 张冠李戴 / 已注销的 token） ----
    # 结构校验挡不住「JWT 字段齐全但签名是编的」，只有真调上游才能确认。
    probe = wb_login.probe_credential_live(credential)
    if not probe.ok:
        _logger.warning("wb_login: 上游验证失败 uid=%s reason=%s %s",
                        meta.get("uid"), probe.reason, probe.message)
        raise HTTPException(status_code=400, detail={
            "message": probe.message, "step": "live_probe",
            "reason": probe.reason})

    # 上游返回的真实账号信息优先于凭证里的声明值（前者可信）
    live_ok, live_msg = probe.ok, probe.message
    profile = probe.profile or {}
    # 顺带把验证阶段**已经拿到**的余额写进库。
    # 不写的话列表就显示 0/0，
    # 而后台只能等整点定时任务或手动点刷新 —— 明明数据已经在手上了。
    balance = probe.balance or {}
    if profile.get("uid"):
        meta["uid"] = str(profile["uid"])
    for src, dst in (("nickname", "nickname"), ("phoneNumber", "phone"),
                     ("enterpriseId", "enterprise_id")):
        if profile.get(src):
            meta[dst] = str(profile[src])
    # 归属归一：上游会把个人版写成 `enterpriseId: "personal"`（哨兵，不是企业 ID）。
    # 不清掉的话，个人号会被当成企业版入库 —— 积分页显示「企业版周期额度」，
    # 请求带 X-Enterprise-Id 后被上游回 14016「企业尚未激活，请重新购买」。
    meta["enterprise_id"] = wb_login._normalize_enterprise_id(meta.get("enterprise_id"))

    uid = meta.get("uid") or wb_login.credential_uid(credential)

    # ── 按 uid 串行化「查重 + 写入」 ────────────────────────────────────
    #
    # 为什么必须加锁：原来是「先 SELECT 看有没有，再 INSERT」两步，
    # 中间没有任何保护。**实测**：8 个并发注册同一个账号，
    # 会建出 6 条重复记录（多个线程都查不到、于是都插入）。
    # 线上那 4 组重复 uid 就是这么来的 —— 用户侧表现为「同一个号出现两行，
    # 一行有余额一行是 0，还不确定该删哪个」。
    #
    # 用进程内锁按 uid 串行即可：本服务是单进程（main.py 起一个 uvicorn），
    # 多进程部署时仍需要数据库唯一索引兜底（DB 层加约束需要迁移，
    # 这里先在应用层堵住；`_find_dup` 也会兜住历史重复数据）。
    _uid_lock = _uid_write_lock(uid)
    with _uid_lock:
        if account_id is not None:
            from admin.routers.accounts import _reauthenticate_account
            acc = _reauthenticate_account(db, account_id, credential, profile, balance)
            db.commit()
            return {"duplicated": True, "message": "原账号重新登录成功，历史记录与绑定已保留",
                    "uid": acc.uid, "live_ok": live_ok, "live_msg": live_msg,
                    "account": {"id": acc.id, "name": acc.name, "uid": acc.uid,
                                "balance_total": acc.balance_total, "balance_remain": acc.balance_remain}}
        return _store_locked(credential, meta, balance, uid, db,
                             live_ok, live_msg)


_uid_locks: dict[str, threading.Lock] = {}
_uid_locks_guard = threading.Lock()


def _uid_write_lock(uid: str) -> threading.Lock:
    """取（或建）该 uid 专属的写锁。

    uid 为空时返回一把全局共享锁 —— 没有 uid 就没法区分账号，
    只能串行（这种情况本来就该拒绝，见上游验证的 uid 校验）。
    """
    key = uid or "__no_uid__"
    with _uid_locks_guard:
        lk = _uid_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _uid_locks[key] = lk
        # 简单防膨胀：锁对象很小，但 uid 无限增长时仍会堆积。
        # 超过阈值就清理「当前没人持有」的锁（acquire 非阻塞探测）。
        if len(_uid_locks) > 2000:
            for k in list(_uid_locks):
                if k != key and _uid_locks[k].acquire(blocking=False):
                    _uid_locks[k].release()
                    _uid_locks.pop(k, None)
        return lk


def _store_locked(credential: str, meta: dict, balance: dict, uid: str,
                  db: Session, live_ok, live_msg) -> dict:
    """持锁执行「查重 + 写入/更新」。逻辑与原来一致，只是被串行化了。"""
    def _apply_balance(acc_obj) -> None:
        """把上游余额落到账号记录上（拿不到就不动，绝不写 0 覆盖）。"""
        if not balance:
            return
        acc_obj.balance_total = int(balance.get("total") or 0)
        acc_obj.balance_remain = int(balance.get("remain") or 0)
        acc_obj.last_sync_at = datetime.utcnow()

    existing: Optional[Account] = None
    if uid:
        existing = (db.query(Account)
                    .filter(Account.uid == uid)
                    .order_by(Account.id.asc())
                    .first())

    if existing:
        # 重复登录 = 刷新同一账号的凭证（token 会过期，重登是常态）
        existing.auth_json = credential
        existing.uid = uid or existing.uid
        existing.enterprise_id = meta.get("enterprise_id") or ""
        existing.domain = meta.get("domain") or ""
        # 昵称缺失时凭证里常是字面量 "null"（本机真实凭证即如此），
        # 统一用 _clean_nick 归一，避免把 "null" 当昵称写进号池。
        nick = _clean_nick(meta.get("nickname"))
        if nick:
            existing.name = nick
        elif not existing.name:
            existing.name = clean_display_name(uid) or "未命名"
        # 重新登录成功 = 人工恢复口径：清掉旧的禁用/失败计数
        existing.status = "active"
        existing.err_count = 0
        existing.breaker_fails = 0
        existing.consecutive_fails = 0
        existing.session_dead_fails = 0
        existing.degrade_until = None
        existing.breaker_until = None
        existing.cool_until = None
        existing.cool_kind = ""
        _apply_balance(existing)
        db.commit()
        db.refresh(existing)
        _logger.info("wb_login: 账号已刷新 uid=%s id=%s 余额=%s/%s",
                     uid, existing.id, existing.balance_remain, existing.balance_total)
        _schedule_post_login_automation(existing.id, existing.name or uid)
        return {
            "duplicated": True,
            "message": "该账号此前已存在，已用最新凭证覆盖更新",
            "uid": uid,
            "live_ok": live_ok, "live_msg": live_msg,
            "account": {"id": existing.id, "name": existing.name, "uid": existing.uid,
                        "balance_total": existing.balance_total,
                        "balance_remain": existing.balance_remain},
        }

    acc = Account()
    acc.auth_json = credential
    acc.uid = uid
    acc.enterprise_id = meta.get("enterprise_id") or ""
    acc.domain = meta.get("domain") or ""
    # 命名优先级：上游昵称 → 手机号 → uid（都用 _clean_nick 归一化，滤掉 "null"）
    acc.name = (_clean_nick(meta.get("nickname")) or _clean_nick(meta.get("phone"))
                or clean_display_name(uid) or "未命名")
    acc.status = "active"
    _apply_balance(acc)
    db.add(acc)
    db.commit()
    db.refresh(acc)
    _logger.info("wb_login: 新账号入库 uid=%s id=%s 余额=%s/%s",
                 uid, acc.id, acc.balance_remain, acc.balance_total)
    _schedule_post_login_automation(acc.id, acc.name or uid)
    return {
        "duplicated": False,
        "message": "登录成功，凭证已加入账号池",
        "uid": uid,
        "live_ok": live_ok, "live_msg": live_msg,
        "account": {"id": acc.id, "name": acc.name, "uid": acc.uid,
                    "balance_total": acc.balance_total,
                    "balance_remain": acc.balance_remain},
    }


@router.post("/start", response_model=StartOut)
def login_start(_: bool = Depends(require_admin)):
    """第 1 步：创建一个登录会话并铺好授权链。

    不涉及用户输入，所以前端进页面即可调用；返回的 `auth_url` 仅用于
    「手动授权」兜底展示，正常流程用不到。
    """
    with _upstream_slot("login_start"):
        try:
            sess = wb_login.start_login()
        except wb_login.WbLoginError as e:
            raise _fail(e, 502)
    return {"sid": sess.sid, "auth_url": sess.plugin_auth_url}


@router.post("/send")
def login_send(body: SendIn, request: Request, _: bool = Depends(require_admin)):
    """第 2 步：给指定手机号发验证码。"""
    ip = client_ip_from_request(request)
    return _send_guarded(body, ip)


#: 上游把「发太勤」翻译成什么样，各平台文案不一，这里只认关键词。
_THROTTLE_WORDS = ("频繁", "限制", "rate", "频率")


def _is_throttle_error(message: str) -> bool:
    text = (message or "").lower()
    return any(word in text for word in _THROTTLE_WORDS)


def _send_guarded(body, ip):
    key = ""
    try:
        mobile = wb_login.normalize_mobile(body.mobile, body.country_code)
        sess = wb_login.get_session(body.sid)
        key = body.country_code + ":" + mobile
        with _session_slot(sess, "send"), _upstream_slot("send"):
            if sess.consumed or sess.expired():
                raise wb_login.WbLoginError("会话已失效", step="session")
            if sess.sms_state_token and (sess.mobile != mobile or sess.country_code != body.country_code.lstrip("+")):
                raise wb_login.WbLoginError("请先完成当前手机号的验证码验证", step="mobile")
            _check_sms_quota(ip, key)
            # An upstream failure or timeout may still have sent an SMS. Keep the quota.
            try:
                out = wb_login.send_sms(sess, mobile, body.country_code)
            except wb_login.WbLoginError as error:
                # 冷却只落在**触发者**身上：旧实现写的是全局 `_sms_exit_blocked_until`
                # （整体封 300 秒），于是群里任何一个人过不了图形验证码，其余人
                # 五分钟内全都发不出去。现在只有这个号码进冷却，别人不受影响。
                if error.reason == "need_captcha" or _is_throttle_error(error.message):
                    sms_budget.note_failure(ip, key, error.reason)
                raise
    except wb_login.WbLoginError as error:
        response = _fail(error, 400 if error.step in ("mobile", "session") else 502)
        if error.step == "sms_send":
            response.headers = {"Retry-After": str(max(SMS_MIN_INTERVAL,
                                                       int(sms_budget.retry_after(ip, key)) + 1))}
        raise response
    except wb_login.httpx.RequestError:
        raise HTTPException(502, detail={"message": "短信发送结果未知，请稍后再试", "step": "sms_send"},
                            headers={"Retry-After": str(SMS_MIN_INTERVAL)}) from None
    return {"ok": True, "expires_in": out.get("expires_in", 60), "retry_after": SMS_MIN_INTERVAL}


@router.post("/verify")
def login_verify(
    body: VerifyIn,
    _: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """第 3 步：校验验证码 → 全自动完成授权 → 换取凭证 → 入号池。

    凭证**先校验后入库**：结构校验 + 上游存活校验都过了才写账号表，
    并按 uid 去重（重复登录同一个号只更新、不新增）。
    """
    try:
        sess = wb_login.get_session(body.sid)
    except wb_login.WbLoginError as e:
        raise _fail(e, 502)

    with _session_slot(sess, "verify"), _upstream_slot("verify"):
        out = _verify_and_store(sess, body.code, db, account_id=body.account_id)
    if out.get("needs_choice"):
        return _account_choice_payload(body.sid, out.get("accounts") or [])
    return _login_payload(out)


@router.post("/select")
def login_select(
    body: SelectAccountIn,
    _: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """多账号时的那一步：用户在前端弹框里选好，再走完登录。

    `index` 来自 `/verify` 的 `accounts[].index`（不是 OneID 的 account_id，
    对外不暴露内部账号标识）。
    """
    try:
        sess = wb_login.get_session(body.sid)
    except wb_login.WbLoginError as e:
        raise _fail(e, 502)

    with _session_slot(sess, "verify"), _upstream_slot("verify"):
        out = _select_and_store(sess, body.index, db)
    if out.get("needs_choice"):          # 理论上不会发生，兜住竞态
        return _account_choice_payload(body.sid, out.get("accounts") or [])
    return _login_payload(out)


def _login_payload(out: dict) -> dict:
    """登录成功后的统一回执（管理端 / 公开端共用同一套字段）。"""
    return {
        "ok": True,
        "duplicated": out["duplicated"],
        "message": out["message"],
        "uid": out["uid"],
        "check": {"live": out["live_ok"], "live_message": out["live_msg"],
                  "format": "ok"},
        "account": out["account"],
        "invitation": out.get("invitation"),
    }


def _account_choice_payload(sid: str, accounts: list[dict]) -> dict:
    """一个手机号挂了多个账号：让前端弹框选，别替用户选。"""
    return {
        "ok": True,
        "needs_account": True,
        "sid": sid,
        "message": "该手机号关联了多个账号，请选择要加入号池的那个",
        "accounts": accounts,
    }


@router.get("/status/{sid}")
def login_status(sid: str, _: bool = Depends(require_admin)):
    """查询会话状态（前端轮询用；也让「刷新页面后继续」成为可能）。"""
    try:
        sess = wb_login.get_session(sid)
    except wb_login.WbLoginError:
        return {"alive": False}
    return {
        "alive": True,
        "mobile": sess.mobile,
        "country_code": sess.country_code,
        "code_sent": bool(sess.sms_state_token),
        "consumed": sess.consumed,
        # 多账号选择：页面刷新后前端能恢复「请选择账号」那一步，
        # 而不是让用户重新发一次验证码。
        "awaiting_choice": bool(getattr(sess, "awaiting_choice", False)),
        "accounts": (wb_login._choice_rows(getattr(sess, "accounts", []))
                     if getattr(sess, "awaiting_choice", False) else []),
        "retry_after": max(0, int(sess.code_sent_at + SMS_MIN_INTERVAL - time.time()) + 1),
        "age": int(time.time() - sess.created),
    }






# ---------------------------------------------------------------------------
# 自助入口凭证校验（2026-11-02 安全事件新增）
# ---------------------------------------------------------------------------
#
# 背景：`/join` 与 `/api/join/*` 曾是完全公开的入口。攻击者用自己的
# WorkBuddy 账号（昵称改成 XSS 载荷）走这条通道入库，2026-11-02 的入侵
# 就是这么发生的。
#
# 现在改为 **fail-closed**：
#   * 后台一张有效凭证都没有 → 整个自助入口关闭（404，不泄露原因）
#   * 生成了凭证 → 请求必须携带其中一张才放行
#
# 凭证从**两处**取（优先级从高到低）：请求体字段 / `X-Join-Invite` 头。
#
# 2026-11-05 起**删掉 query 参数分支**：`?invite_code=` 会原样进 nginx
# access log、浏览器历史与 Referer，等于把一张可用凭证写在日志里。
# 分享链接改用 `#k=<ticket>` fragment（不随请求上送），页面再用它换
# HttpOnly Cookie —— 见 admin/join_gate.py。
#
# 失败一律返回 404 而不是 403 —— 不告诉调用者"入口存在但凭证不对"，
# 避免变成一个可用于探测有效凭证的 oracle。
def _extract_invite_code(body, request: Request) -> str:
    """从请求体 / 请求头里取邀请码。**不再读 query_params。**"""
    code = getattr(body, "invite_code", "") if body is not None else ""
    if not code:
        code = request.headers.get("x-join-invite", "") or ""
    return (code or "").strip()


def _check_join_invite(body, request: Request, db: Session) -> str:
    """校验自助入口凭证。失败直接抛 404（入口关闭或凭证无效，不区分）。

    返回通过校验的明文凭证（调用方在成功入库后用它消耗次数）。
    """
    code = _extract_invite_code(body, request)
    ok, reason = join_invite.check_invite(db, code)
    if not ok:
        _logger.warning("自助入口凭证校验失败 reason=%s ip=%s path=%s",
                        reason, client_ip_from_request(request),
                        request.url.path)
        # 404 而非 403：不暴露"入口存在"这一信息。
        raise HTTPException(status_code=404, detail="页面不存在")
    return code

def _mask_name(name: str) -> str:
    """模糊化账号名（公开接口回显用）：保留首尾，中间打码。"""
    s = (name or "").strip()
    if not s:
        return "***"
    if len(s) <= 2:
        return s[0] + "*"
    if len(s) <= 6:
        return s[0] + "*" * (len(s) - 2) + s[-1]
    return s[:2] + "*" * 4 + s[-2:]


# ---------------------------------------------------------------------------
# 登录后的自动收尾：做成长任务 + 猫猫旅行 + 每日签到
# ---------------------------------------------------------------------------
#
# 为什么要有这一段
# ----------------
# 原来的登录流程只做「入库」就结束了，于是新账号在后台看起来是「半成品」：
#   * 余额 0/0、同步时间是空的（要等整点定时任务或手动点刷新）
#   * 成长任务一个都没做（要手动点「批量做任务」）
#   * 猫猫旅行没领（要手动点）
# 典型表现：「还得我手动完成任务之类的操作」—— 这正是缺了这段。
#
# 为什么放**后台线程**
# --------------------
# 一个账号要做完全部可自动化任务约 5 分钟（见 growth.py 的预算推算）。
# 放在登录请求里同步跑，前端会一直转圈直到 nginx 超时（60s）→ 体验极差；
# 而且会长时间占着并发闸门的名额，把其他登录堵住。
# 所以：登录请求立即返回「注册成功」，收尾工作在守护线程里慢慢做。
#
# 失败绝不影响「注册成功」这个结论 —— 凭证已经入库、可以正常用了。

#: 登录后自动做的事（都做成可开关，便于按需关掉）
POST_LOGIN_AUTOMATION = True

def _run_post_login_automation(account_id: int, name: str) -> dict:
    """后台线程：对一个刚入库的账号做成长任务 + 猫猫旅行 + 签到。

    每一步都独立 try：任一环节失败不影响其它环节，也绝不影响登录结果。
    """
    import time as _t
    from admin.db import SessionLocal
    from admin import backend

    log = logging.getLogger("admin.wb_login_router")
    result = {"errors": [], "pet_credits": 0, "growth_credits": 0, "checkin_credits": 0}
    db = SessionLocal()
    try:
        acc = db.query(Account).filter(Account.id == account_id).first()
        if not acc:
            return {"errors": ["账号不存在"]}
        log.info("wb_login: 登录后收尾开始 id=%s name=%s", account_id, name)
        _t0 = _t.time()

        # ---- 1) 猫猫旅行（领养 +300 / 派猫 / 领奖）----
        try:
            with backend.AccountSession(acc.auth_json) as sess:
                res = sess.run_cat_travel()
                acc.auth_json = sess.updated_json()
                db.commit()
            result["pet_credits"] = res.get("credits") or 0
            if not res.get("ok") or res.get("outcome") == "gate_blocked":
                result["errors"].append("宠物领养或旅行未完成")
            log.info("wb_login: 收尾-猫猫旅行 id=%s outcome=%s credits=%s",
                     account_id, res.get("outcome"), res.get("credits"))
        except Exception as e:
            db.rollback()
            result["errors"].append("宠物任务失败")
            log.warning("wb_login: 收尾-猫猫旅行失败 id=%s: %s", account_id, e)

        # ---- 2) 每日签到 ----
        try:
            with backend.AccountSession(acc.auth_json) as sess:
                st = sess.get_checkin_status()
                if not st.get("today_checked_in"):
                    r = sess.claim_daily_checkin()
                    result["checkin_credits"] = r.get("credit") or 0
                    log.info("wb_login: 收尾-签到 id=%s ok=%s credit=%s",
                             account_id, r.get("ok"), r.get("credit"))
                acc.auth_json = sess.updated_json()
                db.commit()
        except Exception as e:
            db.rollback()
            result["errors"].append("签到失败")
            log.warning("wb_login: 收尾-签到失败 id=%s: %s", account_id, e)

        # ---- 3) 成长任务（含自动领奖）----
        # 必须复用 growth 的 run_accounts：那里沉淀了 accept 落库等待、
        # 节流、复查与自动领取，绕开它就会出现「任务做了但没领」。
        try:
            from admin.routers import growth as growth_router
            r = growth_router.run_accounts([account_id], None, db)
            rows = r.get("results") or []
            if rows:
                first = rows[0]
                result["growth_credits"] = first.get("credit") or 0
                if not first.get("ok") or first.get("budget_exceeded") or first.get("claim_failed"):
                    result["errors"].append("部分成长任务未完成或奖励未领取")
                log.info("wb_login: 收尾-成长任务 id=%s 任务数=%s 领取积分=%s 能量=%s",
                         account_id, len(first.get("tasks") or []),
                         first.get("credit"), first.get("energy"))
        except Exception as e:
            db.rollback()
            result["errors"].append("成长任务失败")
            log.warning("wb_login: 收尾-成长任务失败 id=%s: %s", account_id, e)

        # ---- 4) 再刷一次余额，把上面领到的积分反映出来 ----
        try:
            with backend.AccountSession(acc.auth_json) as sess:
                bal = sess.fetch_balance()
                acc.balance_total = int(bal.get("total", 0) or 0)
                acc.balance_remain = int(bal.get("remain", 0) or 0)
                from admin.routers.accounts import _sync_credit_snapshot
                try:
                    _sync_credit_snapshot(acc, sess.fetch_credit_details())
                except Exception:
                    result["errors"].append("积分到期快照刷新失败")
                acc.auth_json = sess.updated_json()
            acc.last_sync_at = datetime.utcnow()
            db.commit()
            log.info("wb_login: 收尾完成 id=%s 用时%.0fs 余额=%s/%s",
                     account_id, _t.time() - _t0,
                     acc.balance_remain, acc.balance_total)
        except Exception as e:
            db.rollback()
            result["errors"].append("余额刷新失败")
            log.warning("wb_login: 收尾-最终刷新余额失败 id=%s: %s", account_id, e)
    except Exception:
        db.rollback()
        result["errors"].append("自动任务异常")
        log.exception("wb_login: 登录后收尾异常 id=%s（不影响登录结果）", account_id)
    finally:
        db.close()
    return result


def _schedule_post_login_automation(account_id: int, name: str) -> None:
    """Persist and queue onboarding without blocking the login response."""
    from admin.post_login import enqueue_resources
    enqueue_resources(account_id)
    if not POST_LOGIN_AUTOMATION:
        return
    try:
        from admin.post_login import enqueue
        enqueue(account_id, name)
    except Exception:
        _logger.exception("登录后任务提交失败 account_id=%s（不影响入库）", account_id)


# ---------------------------------------------------------------------------
# 并发闸门：保护整个服务不被注册洪峰拖垮
# ---------------------------------------------------------------------------
#
# 结论来自实测（见 docs/workbuddy-phone-login.md 的并发一节）：
# 登录链路的每个请求都会**占住一个工作线程**去等腾讯。300 并发注册时，
# 一个完全无关的静态页请求 p95 从 12ms 涨到 1478ms、最坏 8s ——
# 也就是说注册洪峰会拖慢**整个服务**（含网关 /v1/* 与后台页面）。
#
# 这里的闸门按「每个请求占一个名额」算，超出的请求**立刻**拿到一个
# 人话错误 / 或对轮询直接回 done=false，而不是排队耗死线程。
#
# 为什么在路由层而不是每次上游调用都过闸：
#   * 一个请求期间要多打几次上游（start_login 要 5 次），逐次过闸会嵌套获取，
#     可用容量被腰斩，也不好推理；
#   * 路由层能针对不同端点给不同语义：轮询可以「静默重试」，发码要明确告知。


def _official_poll_core(db: Session, sid: str, ticket: str = "") -> dict:
    """「官方页面接力」的一次轮询：上游拿凭证 → 校验 → 入池。

    返回 `{"done": bool, "masked": str, "reason": str}`；调用方（公开入口
    `admin.platform.workbuddy.public_auth.poll`）只关心 done 与 masked。

    ## 为什么必须存在这个函数

    2026-12-02 报障：官方登录页已经显示「登录成功，请返回 WorkBuddy 继续使用」，
    但插件页一直停在「等待授权确认」，直到 5 分钟过期。

    根因很直接：`public_auth.poll()` 调的是
    `mod._official_poll_core(db, inner_sid, "")`，而 `admin/routers/login.py`
    里**根本没有这个函数** —— 重构时把轮询逻辑挪进了
    `wb_login.fetch_credential_by_state`，调用方没跟着改。于是每一拍都是
    `AttributeError` → 路由 500 → 前端把 500 当成网络抖动继续重试 →
    界面永远「等待授权确认」。上游那边其实早就把凭证发出来了。

    ## 幂等

    同一会话只入库一次：拿到结果后记在会话对象上（`official_result`），
    后续轮询直接返回缓存。否则前端每 2.5s 一拍都会重复 probe 上游并重复入库
    （入库层有 uid 去重，但那等于每拍多打两次上游）。
    """
    try:
        sess = wb_login.get_session(sid)
    except wb_login.WbLoginError as e:
        # 会话没了（15 分钟 TTL 到期 / 服务重启）：这属于**终态**，
        # 继续轮询没有意义，让前端提示重新开始。
        return {"done": False, "terminal": True,
                "reason": str(getattr(e, "message", "") or "登录会话已失效，请重新开始")}

    done_before = getattr(sess, "official_result", None)
    if isinstance(done_before, dict) and done_before.get("done"):
        return dict(done_before)

    state = str(getattr(sess, "plugin_state", "") or "")
    if not state:
        return {"done": False, "terminal": True,
                "reason": "这个会话不是官方登录会话，请重新开始"}

    with _upstream_slot("official_poll"):
        token = wb_login.fetch_credential_by_state(state)
    if not token:
        # 11217「login ing…」：正常待续（上游对无效 state 也回这个码，
        # 所以只能靠会话 TTL 收尾，不能靠码判断）。
        return {"done": False}

    try:
        credential, meta = wb_login.build_credential_from_token(token)
        out = _store_verified_credential(credential, meta or {}, db)
        out["invitation"] = wb_login.try_bind_invitation(sess, credential)
    except HTTPException as exc:
        # 上游给了 token 但过不了校验（伪造 / 已注销 / 账号异常）：
        # 终态失败，不要继续轮询。
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        return {"done": False, "terminal": True,
                "reason": str(detail.get("message") or "凭证校验未通过")}
    except wb_login.WbLoginError as exc:
        return {"done": False, "terminal": True,
                "reason": str(getattr(exc, "message", "") or "换取凭证失败")}

    name = str((out.get("account") or {}).get("name") or out.get("uid") or "")
    result = {"done": True, "masked": _mask_name(name)}
    sess.official_result = result
    _logger.info("wb_login: 官方接力入池成功 sid=%s uid=%s", sid[:8], out.get("uid"))
    return result


def _upstream_wait() -> float:
    """上游名额的最长等待（秒）。0 = 立即 503（旧行为）。

    为什么要等而不是立刻 503：名额被占满的典型原因是**别人也在正常注册**，
    不是拥塞。立即回 503 会把「三秒后就能过」变成「点几十下都过不去」，
    前端看起来就是入口死了。8 个名额、每个请求只占一次往返，等 5 秒足够
    让绝大多数瞬时尖峰平顺过去；真堵死才 503。
    """
    try:
        return max(0.0, min(30.0, float(getattr(settings, "JOIN_UPSTREAM_WAIT", 5))))
    except (TypeError, ValueError):
        return 5.0


def _upstream_slot(reason: str):
    """占用一个「上游登录请求」名额；满了先有界等待，仍拿不到才 503。"""
    class _Ctx:
        def __enter__(self_inner):
            if not wb_login.GATE.acquire(timeout=_upstream_wait()):
                raise HTTPException(
                    status_code=503,
                    detail={"message": "当前登录人数较多，请稍后重试",
                            "step": "busy", "reason": reason},
                    headers={"Retry-After": "3"})
            return self_inner

        def __exit__(self_inner, *exc):
            wb_login.GATE.release()
            return False

    return _Ctx()


def _session_slot(sess, reason: str):
    """Claim one session operation without tying up a worker on its RLock."""
    class _Ctx:
        def __enter__(self_inner):
            if not sess.lock.acquire(blocking=False):
                raise HTTPException(
                    status_code=409,
                    detail={"message": "该登录会话正在处理中，请稍后重试",
                            "step": "busy", "reason": reason},
                    headers={"Retry-After": "2"})
            return self_inner

        def __exit__(self_inner, *exc):
            sess.lock.release()
            return False

    return _Ctx()


def _try_session_slot(sess):
    class _Ctx:
        acquired = False

        def __enter__(self_inner):
            self_inner.acquired = sess.lock.acquire(blocking=False)
            return self_inner.acquired

        def __exit__(self_inner, *exc):
            if self_inner.acquired:
                sess.lock.release()
            return False

    return _Ctx()



def join_start(body: JoinIn, request: Request, db: Session = Depends(get_db)):
    """公开：发起一次注册会话（需后台生成的凭证）。"""
    _check_join_invite(body, request, db)
    with _upstream_slot("join_start"):
        try:
            sess = wb_login.start_login()
        except wb_login.WbLoginError as e:
            raise _fail(e, 502)
    return {"sid": sess.sid}



def join_send(body: JoinIn, request: Request, db: Session = Depends(get_db)):
    """公开：发短信验证码（需后台生成的凭证）。"""
    _check_join_invite(body, request, db)
    ip = client_ip_from_request(request)
    return _send_guarded(body, ip)



def join_verify(body: JoinIn, request: Request, db: Session = Depends(get_db)):
    """公开：校验验证码 → 自动完成授权 → 凭证校验 → 入库。

    与管理端**共用 `_verify_and_store`**，所以两条路对「什么算合法凭证」
    的判定完全等价，不会出现「公开端宽松一点」这种后门。

    返回刻意只说「注册成功」：本流程等价于用手机号注册/登录这个服务，
    不向用户暴露「凭证正在被收进号池」这类内部实现细节。
    """
    invite = _check_join_invite(body, request, db)
    try:
        sess = wb_login.get_session(body.sid)
    except wb_login.WbLoginError as e:
        raise _fail(e, 502)

    with _session_slot(sess, "verify"), _upstream_slot("verify"):
        out = _verify_and_store(sess, body.sms_code, db)

    if out.get("needs_choice"):
        # 多账号：这次还没有入库，**不能**消耗邀请码次数。
        return {"ok": True, "needs_account": True, "sid": body.sid,
                "accounts": out.get("accounts") or [],
                "message": "该手机号关联了多个账号，请选择要连接的账号"}

    # 真正入库成功后才消耗凭证次数（前面失败不浪费邀请码）。
    join_invite.consume_invite(db, invite)

    # 公开接口**不回显** uid / 账号 id，只回模糊化的账号名，
    # 避免陌生人靠反复登录枚举号池内容。
    return {
        "ok": True,
        "already": out["duplicated"],
        "message": "注册成功",
        "masked": _mask_name(out["account"].get("name") or out["uid"]),
        "invitation": out.get("invitation"),
    }


# ---------------------------------------------------------------------------
# 兜底：官方页面接力（当上游要求图形验证码时用这个）
# ---------------------------------------------------------------------------
#
# 纯协议模式会卡在图形验证码上（腾讯的 `collect` 参数是 VMP+TEA 混淆的
# 行为指纹，密钥还随版本轮换 —— 纯协议无法产出，见 docs/workbuddy-captcha-assessment.md）。
#
# 这时最稳的办法是**让用户自己去官方页面过验证码**，我们只负责把结果接回来：
#   * 官方登录页**没有** X-Frame-Options / frame-ancestors（已实测），
#     所以可以原样内嵌到本站 iframe 里，用户看不出跳转；
#   * `/v2/plugin/auth/token?state=` 轮询**不需要任何 cookie**（已实测），
#     所以服务端能独立拿到凭证，不必碰用户会话；
#   * 全程不需要客户端：官方页面走完之后，凭证是靠 state 从服务端换的，
#     不依赖那个 `workbuddy://` 私有协议回调。





