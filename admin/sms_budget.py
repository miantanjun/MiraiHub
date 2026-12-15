"""短信发码预算：把「一个人发码 → 全体静默」拆成四层互不牵连的节流。

## 为什么重写（2026-12-02 报障）

开放注册入口 `/join` 的现象：群里发出去让大家接码，只要有一个人卡在
验证码上，其余人全发不出去；一小时内超过十来个人，入口对所有人关闭。

根因不在上游，在 `admin/routers/login.py::_check_sms_quota` 里的三个
**进程级全局**变量：

  * ``_sms_exit_last``         任何人发码成功 → 之后 60 秒 **全体** 429；
  * ``_sms_exit_blocked_until`` 任何人触发 need_captcha / 频率限制 → 全体封 300 秒；
  * ``_sms_exit_hits``          全服务每小时只有 10 条额度，用完这一小时全关。

也就是说：第 11 个人开始，入口对**已经注册成功的人**也关闭；有人过一次
图形验证码，其余人 5 分钟内一律 429。任何一个人都能靠一个请求把整个公开
入口按停 —— 这是本地串行点，不是上游保护。

## 现在的四层

| 层 | 维度 | 默认 | 语义 |
|----|------|------|------|
| 1 | 手机号 | 60 秒一次 | **上游真实要求**，保留 |
| 2 | 客户端 IP | 10 次/小时 | 防单 IP 刷；只惩罚该 IP |
| 3 | 手机号 | 失败冷却 60 秒 | 频率/限制类失败只冷却触发它的号码 |
| 3' | 手机号 | 图形验证码 300 秒 | 风险在号码上，**不牵连同 IP 的其他人** |
| 4 | 全出口 | 30 次/分钟令牌桶 | 保护上游出口，桶空只减速、不封停 |

第 4 层只在上游连续 3 次报错时**降速**（30 → 5 次/分钟，30 秒后自动恢复）。
降速而不是封停：封停等于整站停摆，而令牌桶本来就能让上游喘口气。

所有阈值都能在后台「运行配置」里实时改（见 `admin/runtime_settings.py`
的 `G_AUTH` 分组），改完立即生效、无需重启。
"""
from __future__ import annotations

import threading
import time

from fastapi import HTTPException

from admin.config import settings

_LOCK = threading.Lock()

#: 该 IP 近一小时的发码时间戳。**直接暴露**：自测脚本 `clear()` 即清空预算。
ip_hits: dict[str, list[float]] = {}
#: 号码 → 上次发码时间戳（键形如 `86:138****0000`）。
mobile_last: dict[str, float] = {}

#: 冷却表：`mobile:<键>` / `ip:<地址>` → 到期时间戳。
_cooldown: dict[str, float] = {}
#: 全出口连续失败的时间戳，用于决定要不要降速。
_failures: list[float] = []
#: 降速到期时间戳。
_degrade_until: float = 0.0
#: 令牌桶当前余量与上次结算时刻。
_tokens: float | None = None
_token_at: float = 0.0

#: 连续失败达到这个数就降速。
_DEGRADE_AFTER = 3
#: 失败计数的观察窗口（秒）。
_FAILURE_WINDOW = 120.0
#: 统计表最长的保留时间（秒）；超过即回收，避免被刷成内存泄漏。
_RETAIN = 3600.0
#: 回收节奏（秒）。每次发码都全表扫一遍在公开入口上不划算。
_PRUNE_INTERVAL = 30.0
_last_prune: float = 0.0


# ---------------------------------------------------------------------------
# 阈值：每次调用实时读 settings，后台改完立即生效
# ---------------------------------------------------------------------------

def _int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(getattr(settings, name, default)))
    except (TypeError, ValueError):
        return max(minimum, default)


def _float(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(getattr(settings, name, default)))
    except (TypeError, ValueError):
        return max(minimum, default)


def _mobile_interval() -> int:
    return _int("SMS_MOBILE_INTERVAL", 60)


def _per_hour() -> int:
    return _int("SMS_MAX_PER_HOUR", 10)


def _fail_cooldown() -> float:
    return _float("SMS_FAIL_COOLDOWN", 60)


def _captcha_cooldown() -> float:
    return _float("SMS_CAPTCHA_COOLDOWN", 300)


def _degrade_seconds() -> float:
    return _float("SMS_DEGRADE_SECONDS", 30)


def _rate(now: float) -> float:
    """全出口速率（次/秒）。降速期内取更低的那一档。"""
    per_min = (_int("SMS_DEGRADED_PER_MINUTE", 5, 1)
               if _degrade_until > now
               else _int("SMS_GLOBAL_PER_MINUTE", 30, 1))
    return per_min / 60.0


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------

def _reject(message: str, wait: float) -> HTTPException:
    """429 + Retry-After（秒，向上取整，至少 1）。"""
    seconds = max(1, int(wait) + 1)
    return HTTPException(status_code=429, detail=message,
                         headers={"Retry-After": str(seconds)})


def _keys(ip: str, mobile_key: str) -> tuple[str, ...]:
    keys = [f"ip:{ip}"] if ip else []
    if mobile_key:
        keys.append(f"mobile:{mobile_key}")
    return tuple(keys)


def check(ip: str, mobile_key: str = "") -> None:
    """占用一次发码预算。超限抛 429（带 Retry-After），不抛就代表可以发。

    记账在**发码之前**完成：上游失败也照样占配额（否则上游被刷穿时
    本地计数永远是 0，等于没有保护）。失败后由 `note_failure` 补冷却。
    """
    global _token_at, _tokens
    now = time.monotonic()
    with _LOCK:
        # 1) 冷却：只惩罚触发者，绝不牵连同站的其他人
        for key in _keys(ip, mobile_key):
            until = _cooldown.get(key, 0.0)
            if until > now:
                raise _reject("短信发送冷却中，请稍后再试", until - now)

        # 2) 号码 60 秒（上游真实要求）
        interval = _mobile_interval()
        if mobile_key and interval > 0:
            last = mobile_last.get(mobile_key, 0.0)
            if last and (now - last) < interval:
                remaining = interval - (now - last)
                raise _reject("该手机号发送过于频繁，请 %d 秒后再试" % (int(remaining) + 1),
                              remaining)

        # 3) 该 IP 每小时（只惩罚这个 IP）
        per_hour = _per_hour()
        if per_hour > 0:
            hits = [t for t in ip_hits.get(ip, ()) if now - t < _RETAIN]
            ip_hits[ip] = hits
            if len(hits) >= per_hour:
                raise _reject("本小时发送次数已达上限，请稍后再试", _RETAIN - (now - hits[0]))

        # 4) 全出口令牌桶
        rate = _rate(now)
        capacity = max(1.0, rate * 60.0)
        tokens = capacity if _tokens is None else min(capacity, _tokens + (now - _token_at) * rate)
        if tokens < 1.0:
            _tokens, _token_at = tokens, now
            raise _reject("短信出口排队中，请稍后重试", (1.0 - tokens) / rate)
        _tokens, _token_at = tokens - 1.0, now

        # 记账
        if mobile_key:
            mobile_last[mobile_key] = now
        ip_hits.setdefault(ip, []).append(now)
        _maybe_prune(now)


def note_failure(ip: str, mobile_key: str = "", reason: str = "") -> float:
    """记一次失败，返回建议的 Retry-After 秒数。

    * ``need_captcha`` —— 上游要图形验证码，风险在**号码**上，只冷该号码；
      同一出口 IP 的其他朋友完全不受影响（旧实现是全体静默 300 秒）。
    * 其它（频率 / 限制 / 超时）—— 冷该号码，并让全出口降速 30 秒。
    """
    global _degrade_until
    now = time.monotonic()
    captcha = reason == "need_captcha"
    seconds = _captcha_cooldown() if captcha else _fail_cooldown()
    with _LOCK:
        key = (f"mobile:{mobile_key}" if mobile_key else "") or (f"ip:{ip}" if ip else "")
        if key and seconds > 0:
            _cooldown[key] = max(_cooldown.get(key, 0.0), now + seconds)
        if not captcha:
            _failures.append(now)
            _failures[:] = [t for t in _failures if now - t <= _FAILURE_WINDOW]
            if len(_failures) >= _DEGRADE_AFTER:
                _degrade_until = now + _degrade_seconds()
                _failures.clear()
    return retry_after(ip, mobile_key)


def retry_after(ip: str, mobile_key: str = "") -> float:
    """该身份还差多少秒才能再发（0 表示立刻可以）。"""
    now = time.monotonic()
    with _LOCK:
        waits = [max(0.0, _cooldown.get(key, 0.0) - now) for key in _keys(ip, mobile_key)]
        if mobile_key:
            last = mobile_last.get(mobile_key, 0.0)
            interval = _mobile_interval()
            if last and interval > 0:
                waits.append(max(0.0, interval - (now - last)))
    return max(waits) if waits else 0.0


def snapshot() -> dict:
    """诊断快照（后台展示 / 自测断言用）。"""
    now = time.monotonic()
    with _LOCK:
        tokens = _tokens
        return {
            "ips": len(ip_hits),
            "mobiles": len(mobile_last),
            "cooldowns": sum(1 for until in _cooldown.values() if until > now),
            "degraded": _degrade_until > now,
            "failures": len(_failures),
            "tokens": None if tokens is None else round(tokens, 2),
        }


def reset() -> None:
    """清空全部预算（测试与手动排障用）。"""
    global _tokens, _token_at, _degrade_until, _last_prune
    with _LOCK:
        ip_hits.clear()
        mobile_last.clear()
        _cooldown.clear()
        _failures.clear()
        _degrade_until = 0.0
        _tokens = None
        _token_at = 0.0
        _last_prune = 0.0


def _maybe_prune(now: float) -> None:
    """按节奏回收过期条目（调用方必须已持锁）。"""
    global _last_prune
    if now - _last_prune < _PRUNE_INTERVAL:
        return
    _last_prune = now
    _prune(now)


def _prune(now: float) -> None:
    """回收过期条目；调用方必须已持锁。"""
    for ip, hits in list(ip_hits.items()):
        kept = [t for t in hits if now - t < _RETAIN]
        if kept:
            ip_hits[ip] = kept
        else:
            del ip_hits[ip]
    for key, stamp in list(mobile_last.items()):
        if now - stamp > _RETAIN:
            del mobile_last[key]
    for key, until in list(_cooldown.items()):
        if until <= now:
            del _cooldown[key]
