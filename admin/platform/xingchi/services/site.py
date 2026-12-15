"""星驰站点的**账号面**接口（不是模型网关）。

## 为什么要单独一个模块

本平台的模型调用面（`core/client.py` + `gateway.py`）走 `api.xingchiapi.com`
的 `/v1/responses`，凭证是 `sk-` API Key。但「批量建号」需要的是**站点账号面**：

    POST /api/v1/auth/refresh    refresh_token → access_token（一次性轮换）
    GET  /api/v1/auth/me         余额 / 并发 / 站点状态
    POST /api/v1/user/checkin    签到领额度
    POST /api/v1/keys            建 `sk-` key（group_id=3 是「GPT公益」）

两条面鉴权方式不同（Bearer access_token vs sk-key），失败语义也不同：
模型面 401 只要换号，账号面 401 往往意味着 refresh_token 被轮换掉了。
混在一个客户端里最容易出「以为号死了、其实是 token 没写回」的事故，所以分开放。

## refresh_token 是一次性的（2026-12-02 实测）

`POST /api/v1/auth/refresh` 每成功一次就作废旧 token、发新的。因此：

  · 同一账号的 refresh **必须串行** —— 并发两个请求会一个成功一个 401，
    更糟的是成功那个的新 token 可能被失败那个的旧值覆盖，账号就废了；
  · 刷新成功后要**立刻**写回（`save_rotated`），不能攒着。

## 和本地号池的关系

本地的号池单位是「一把 sk-key」（见 `services/accounts.py`）。批量建号拿到
`refresh_token` 后走 `provision_fast()`：refresh → checkin → create_key，
把建出来的 `sk-` key 交给号池入库。`refresh_token` 一并写进 `auth_json`，
后续签到 / 补建 key 都靠它。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request

logger = logging.getLogger("admin.platform.xingchi.site")

#: 站点主域（账号面 / 网页）。模型面在 `api.` 子域，见 core/endpoints.py。
SITE = "https://xingchiapi.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

#: 每账号一把刷新锁。refresh_token 一次性，同号并发刷新必然互相作废。
_REFRESH_LOCKS: dict[str, threading.Lock] = {}
_REFRESH_GUARD = threading.Lock()


def _lock_for(account_id) -> threading.Lock:
    key = str(account_id)
    with _REFRESH_GUARD:
        lock = _REFRESH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REFRESH_LOCKS[key] = lock
        return lock


def _req(path: str, *, method: str = "GET", token: str = "", body: dict | None = None,
         timeout: float = 45.0) -> tuple[int, dict]:
    """打一次站点账号面。返回 (状态码, JSON)；网络层异常原样抛给调用方。"""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(SITE + path, data=data, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("Origin", SITE)
    req.add_header("Referer", SITE + "/")
    req.add_header("User-Agent", UA)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        try:
            return exc.code, json.loads(raw or "{}")
        except Exception:  # noqa: BLE001
            return exc.code, {"raw": raw}


def _info(account) -> dict:
    try:
        data = json.loads(account.auth_json or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ---------------------------------------------------------------------------
# 刷新 / 读余额
# ---------------------------------------------------------------------------
def refresh_account(account) -> dict:
    """刷新 token + 余额。返回新的 auth 片段（调用方负责落库）。

    refresh 已失效时退一步用 `access_token` 读余额（它活 24 小时）——
    至少让控制台上的数字是对的，同时在返回值里标记 `degraded` 提示要重新登录。
    `degraded` 分支**绝不能碰 token**：那里只能读到余额，写回去会把还能用的
    access_token 也弄坏。
    """
    info = _info(account)
    rt = info.get("refresh_token")
    if not rt:
        raise RuntimeError("缺少 refresh_token，需要用浏览器重新登录一次")

    status, payload = _req("/api/v1/auth/refresh", method="POST", body={"refresh_token": rt})
    if status != 200 or payload.get("code") != 0:
        at = info.get("access_token")
        if at:
            st, me_payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=at)
            if st == 200 and me_payload.get("code") == 0:
                d = me_payload.get("data") or {}
                return {
                    "balance": d.get("balance"),
                    "concurrency": d.get("concurrency"),
                    "user_id": d.get("id"),
                    "site_status": d.get("status"),
                    "degraded": "refresh_token 已失效，仅用 access_token 读到余额；"
                                "续期需要浏览器重新登录",
                }
        # 站点把账号禁用时，refresh 只回一个干巴巴的 401，和「token 被轮换掉」
        # 长得一模一样。这里把 USER_INACTIVE 抬成明确错误，上游才能据此
        # 判「真封号」并即时停用，而不是当普通会话过期反复重试。
        low = json.dumps(payload or {}, ensure_ascii=False).lower()
        if "user_inactive" in low or "not active" in low:
            raise RuntimeError(f"USER_INACTIVE 站点已禁用该账号（refresh 失败 {status} "
                               f"{str(payload)[:160]}）")
        raise RuntimeError(f"refresh 失败 {status} {str(payload)[:160]}")

    data = payload.get("data") or {}
    out = {
        "refresh_token": data.get("refresh_token") or rt,
        "access_token": data.get("access_token"),
        "token_expires_in": data.get("expires_in"),
    }
    access = data.get("access_token")
    if access:
        st, me_payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=access)
        if st == 200 and me_payload.get("code") == 0:
            d = me_payload.get("data") or {}
            out["balance"] = d.get("balance")
            out["concurrency"] = d.get("concurrency")
            out["user_id"] = d.get("id")
            out["site_status"] = d.get("status")
    return out


def refresh_balance_only(account) -> dict:
    """只读余额，**不轮换 refresh_token**。

    余额是只读观测，不该有「把正在跑的请求踢成 401」这种副作用。
    优先用 `access_token` 打 `/auth/me`；只有它过期（401/403）时才回退完整刷新。
    """
    info = _info(account)
    access = info.get("access_token") or ""
    if access:
        st, payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=access)
        if st == 200 and payload.get("code") == 0:
            d = payload.get("data") or {}
            return {
                "balance": d.get("balance"),
                "concurrency": d.get("concurrency"),
                "user_id": d.get("id"),
                "site_status": d.get("status"),
            }
        if st not in (401, 403):
            raise RuntimeError(f"读余额失败 {st} {str(payload)[:120]}")
    return refresh_account(account)


def is_session_dead(message) -> bool:
    """这条错误是不是「站点会话已经作废」（只能重登，退避重试没用）。"""
    text = str(message or "").lower()
    return ("refresh 401" in text or "invalid refresh" in text
            or "token_expired" in text or "refresh_token_invalid" in text)


def relogin(account) -> dict:
    """用账号里存的邮箱 + 密码重新登录，换回一套全新的 token。

    站点登录接口带 Cloudflare Turnstile，纯 HTTP 打不动
    （实测 `400 TURNSTILE_VERIFICATION_FAILED`），只能借本机 Chromium
    过一遍人机验证。所以这条路很慢（几十秒）且需要桌面环境 ——
    只允许人手触发的「刷新 / 签到」调用，不要放进定时任务。

    返回 `{refresh_token, access_token, balance, user_id, ...}`，落库由调用方做。
    """
    from admin.platform.xingchi.services import browser as xbrowser

    info = _info(account)
    email = str(info.get("uid") or getattr(account, "uid", "") or "").strip()
    password = str(info.get("password") or "")
    if not email:
        raise RuntimeError("凭证里没有邮箱，无法自动重新登录")
    if not password:
        raise RuntimeError("凭证里没有密码，无法自动重新登录")

    got = xbrowser.relogin(email, password)
    out = {
        "refresh_token": got.get("refresh_token"),
        "access_token": got.get("auth_token"),
        "user_id": got.get("user_id"),
        "balance": got.get("balance"),
    }
    # localStorage 里的 user.balance 可能是登录前那一页的旧值，再打一次
    # /auth/me 才是准的（同时能拿到并发数与站点状态）。
    access = out.get("access_token")
    if access:
        status, payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=access)
        if status == 200 and payload.get("code") == 0:
            data = payload.get("data") or {}
            out["balance"] = data.get("balance")
            out["concurrency"] = data.get("concurrency")
            out["user_id"] = data.get("id") or out.get("user_id")
            out["site_status"] = data.get("status")
        else:
            logger.info("星驰重登后读 /auth/me 失败 %s：%s", status, str(payload)[:120])
    if not out.get("refresh_token"):
        raise RuntimeError("登录成功但站点没有返回 refresh_token")
    return out


# ---------------------------------------------------------------------------
# 签到
# ---------------------------------------------------------------------------
def checkin_account(account) -> dict:
    """签到一次。内部要 refresh 拿 access_token —— 受同号刷新锁保护。"""
    with _lock_for(getattr(account, "id", "") or ""):
        info = _info(account)
        rt = info.get("refresh_token")
        if not rt:
            return {"supported": True, "ok": False, "error": "缺少 refresh_token"}
        st, payload = _req("/api/v1/auth/refresh", method="POST", body={"refresh_token": rt})
        if st != 200 or payload.get("code") != 0:
            return {"supported": True, "ok": False, "error": f"refresh {st}"}
        data = payload.get("data") or {}
        token = data.get("access_token")
        st2, res = _req("/api/v1/user/checkin", method="POST", token=token)
        body = res.get("data") or {}
        new_rt = data.get("refresh_token")
        if st2 == 200 and res.get("code") == 0:
            return {"supported": True, "ok": True, "amount": body.get("amount"),
                    "balance": body.get("new_balance"), "new_refresh": new_rt,
                    "new_access": token}
        if res.get("reason") == "CHECKIN_ALREADY_CLAIMED":
            return {"supported": True, "ok": True, "already": True,
                    "new_refresh": new_rt, "new_access": token}
        # 把 HTTP 状态写进 error：调用方按 "429" 判退避时不能漏。
        # `new_refresh` 一并带出：refresh 已经成功过（一次性 token 已轮换），
        # 调用方必须落库，否则这个号下次续期会拿旧 token 撞 401。
        return {"supported": True, "ok": False,
                "error": f"checkin {st2} {str(res)[:180]}",
                "new_refresh": new_rt, "new_access": token}


def checkin_gap() -> float:
    """签到号间隔秒数（默认 2.5）；`XINGCHI_CHECKIN_GAP` 可覆盖，设 0 关掉限速。"""
    try:
        return max(0.0, float(os.environ.get("XINGCHI_CHECKIN_GAP") or 2.5))
    except (TypeError, ValueError):
        return 2.5


def save_rotated(account, result: dict, db) -> None:
    """把一次 refresh 换出来的新 token 立刻写回。

    refresh_token 一次性：只要 refresh 成功过，旧值就已经作废。签到失败时
    若不写回，这个号下次续期就是 401，只能重登。
    """
    if not (result.get("new_refresh") or result.get("new_access")):
        return
    info = _info(account)
    if result.get("new_refresh"):
        info["refresh_token"] = result["new_refresh"]
        info["token_updated_at"] = int(time.time() * 1000)
    if result.get("new_access"):
        info["access_token"] = result["new_access"]
    account.auth_json = json.dumps(info, ensure_ascii=False)
    if db is not None:
        db.add(account)
        db.commit()


def checkin_with_retry(account, db=None) -> dict:
    """签到一次；撞 429 退避 12 秒重试一次。

    定时任务和控制台「全部签到」都走这里 —— 两条入口都是「号池一次性连打」，
    限速与退避必须同一套，否则换个按钮点就又撞频控。
    """
    result = checkin_account(account)
    if not result.get("ok") and db is not None:
        save_rotated(account, result, db)  # 先保 token，再决定要不要重试
    if not result.get("ok") and "429" in str(result.get("error") or ""):
        time.sleep(12)
        result = checkin_account(account)
        if result.get("ok") and db is not None:
            save_rotated(account, result, db)
    return result


# ---------------------------------------------------------------------------
# 建 key / 新号三件套
# ---------------------------------------------------------------------------
def create_key(access_token: str, *, name: str = "miraihub-auto",
               group_id: int = 3) -> dict:
    """在站点上建一个 API Key。`group_id=3` 是「GPT公益」。"""
    status, payload = _req("/api/v1/keys", method="POST", token=access_token,
                           body={"name": name, "group_id": group_id})
    if status != 200 or payload.get("code") != 0:
        raise RuntimeError(f"建 key 失败 {status} {str(payload)[:160]}")
    return payload.get("data") or {}


def provision_fast(account, *, group_id: int = 3, key_name: str = "miraihub-auto") -> dict:
    """新建账号的三件套（refresh → checkin → create_key），**尽量少的往返**。

    走一次 refresh 拿 access_token，后续 me / checkin / create_key 全复用它：

        refresh → (已签到时才 me) → checkin → create_key

    返回落库用的 auth 片段 + 这次的结果摘要。
    """
    info = _info(account)
    rt = info.get("refresh_token")
    if not rt:
        raise RuntimeError("缺少 refresh_token")

    st, payload = _req("/api/v1/auth/refresh", method="POST", body={"refresh_token": rt})
    if st != 200 or payload.get("code") != 0:
        raise RuntimeError(f"refresh 失败 {st} {str(payload)[:140]}")
    data = payload.get("data") or {}
    access = data.get("access_token") or ""
    patch: dict = {
        "refresh_token": data.get("refresh_token") or rt,
        "access_token": access,
    }
    result: dict = {}

    # 签到：成功会直接给 new_balance，不必再单独 me
    amount = None
    balance = None
    if access:
        st2, ci = _req("/api/v1/user/checkin", method="POST", token=access)
        body = ci.get("data") or {}
        if st2 == 200 and ci.get("code") == 0:
            amount = body.get("amount")
            balance = body.get("new_balance")
            result["checkin"] = "ok"
        elif ci.get("reason") == "CHECKIN_ALREADY_CLAIMED":
            result["checkin"] = "already"
            st3, me_payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=access)
            if st3 == 200 and me_payload.get("code") == 0:
                d = me_payload.get("data") or {}
                balance = d.get("balance")
                patch["concurrency"] = d.get("concurrency")
                patch["user_id"] = d.get("id")
        else:
            result["checkin"] = f"failed:{ci.get('reason') or st2}"

    if balance is not None:
        patch["balance"] = balance
        result["balance"] = balance
    if amount is not None:
        result["amount"] = amount

    # 建 key（新号没 key 等于不能用）
    if access and not info.get("key"):
        key = create_key(access, name=key_name, group_id=group_id)
        patch.update({
            "key": key.get("key"),
            "key_id": key.get("id"),
            "group": (key.get("group") or {}).get("name"),
            "group_id": key.get("group_id"),
        })
        result["key"] = "created"
    return {"patch": patch, "result": result}


# ---------------------------------------------------------------------------
# 诊断
# ---------------------------------------------------------------------------
def diagnose_bans(accounts, db) -> dict:
    """逐个号打 /auth/me，把站点回 `USER_INACTIVE` 的标记为 disabled。

    被站点禁用的号在 refresh 时只会拿到一个干巴巴的 401，和「token 被轮换掉」
    长得一模一样。只有 /auth/me 才会看到 `USER_INACTIVE` —— 这是唯一可靠信号。
    """
    out = {"checked": 0, "banned": [], "healthy": 0, "unknown": []}
    for acc in accounts:
        info = _info(acc)
        token = info.get("access_token")
        if not token:
            out["unknown"].append(acc.uid)
            continue
        out["checked"] += 1
        try:
            status, payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=token)
        except Exception:  # noqa: BLE001 - 单号连不上不能中断整批
            out["unknown"].append(acc.uid)
            continue
        low = json.dumps(payload or {}, ensure_ascii=False).lower()
        if "user_inactive" in low or "not active" in low:
            from admin.platform.xingchi.services import accounts as _accounts

            detail = json.dumps(payload or {}, ensure_ascii=False)[:300]
            _accounts.mark_site_banned(
                None, acc, detail=detail,
                reason="USER_INACTIVE 站点已禁用该账号（diagnose_bans）")
            acc.last_err_msg = "USER_INACTIVE 站点已禁用该账号"
            info["site_status"] = "banned"
            acc.auth_json = json.dumps(info, ensure_ascii=False)
            db.add(acc)
            out["banned"].append({"id": acc.id, "email": acc.uid})
        elif status == 200 and (payload or {}).get("code") == 0:
            info["site_status"] = "active"
            acc.auth_json = json.dumps(info, ensure_ascii=False)
            db.add(acc)
            out["healthy"] += 1
        else:
            out["unknown"].append(acc.uid)
    db.commit()
    return out
