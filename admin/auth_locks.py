"""按账号的「刷新令牌互斥」—— 全仓唯一的一把锁。

为什么必须有它
==============
上游对 **refreshToken 反重放**：同一个 RT 被消费过之后再用，返回 `12153`，
并且**把整条 RT 链作废** —— 那个号从此恒 401，只能人工重新登录。

（这条是 `linguo2625469/workbuddy2api-panel` PR #217 实测出来的：
「同账号 refresh 单飞，避免 RT 复用撞 12153 掉登录」。）

而 `converter.CredentialManager` 的 `_lock` 是**实例级**的，
`AccountSession(a.auth_json)` 每建一个实例就是一把新锁 —— 它挡不住并发。
所以并发刷新必须靠**进程级、按 uid 分片**的锁来串行化。

我们原来有两套锁，互相不认识
----------------------------
* `routers/proxy.py`：`_ACCOUNT_AUTH_LOCKS[hash(uid) % 64]` —— 只包住
  「对话请求建会话 + 立即刷新」这一段；
* `admin/maintenance.py`：`_batch_lock`（**全局**一把，按下 `<g>`）——
  后台任务（保活 / 签到 / 余额）走这个。

两套锁不互斥。于是**同一个账号**完全可能同时被：
  ① 一个对话请求（proxy 的锁）
  ② 每晚 22:00 的保活（maintenance 的锁）
各自拿旧 RT 去刷 —— 谁后到谁撞 12153，整条链作废。

这可以直接解释「号在半夜自己死掉、白天还能用一会儿」的现象：
保活刷挂了 RT，access token 靠无状态验签再撑几天，然后一起 401。

所以这里统一成**按 uid 分片的一把锁**，三处都用它：
* `routers/proxy.py` 的 `_account_session_safe`
* `scheduler.py` 的保活刷新
* `admin/relogin.py` 的重登

为什么是分片而不是每 uid 一把
----------------------------
号池上千时每 uid 一把就得维护上千个 Lock 并考虑回收。固定 64 片是
`proxy.py` 原本的做法：冲突概率 1/64，代价可忽略，且永不需要回收。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager

#: 分片数。与 `proxy.py` 历史值保持一致，避免改动行为。
STRIPES = 64

#: 分片锁表。模块级单例 —— 所有调用方拿到的必须是同一批锁，
#: 否则「统一」就是假的。
_LOCKS = tuple(threading.Lock() for _ in range(STRIPES))


def _key(uid: str = "", account_id: int = 0) -> int:
    """锁的键：**uid 优先**。

    必须用 uid 而不是自增 id：同一个号在不同路径上可能是
    「ORM 对象拿到的 id」和「登录链拿到的 uid」，用 id 会分到两把锁。
    只有 uid 为空（历史行）时才退回 id。
    """
    token = str(uid or "").strip()
    if token:
        return hash(token) % STRIPES
    return hash(int(account_id or 0)) % STRIPES


def lock_for(uid: str = "", account_id: int = 0) -> threading.Lock:
    """拿到这个账号对应的那把锁（可直接 `with`）。"""
    return _LOCKS[_key(uid, account_id)]


@contextmanager
def account_lock(uid: str = "", account_id: int = 0, *, label: str = ""):
    """`with account_lock(uid=...)` —— 按账号串行化刷新。

    `label` 只用于排障日志，不参与逻辑。
    """
    lock = lock_for(uid, account_id)
    lock.acquire()
    try:
        yield lock
    finally:
        try:
            lock.release()
        except RuntimeError:
            pass
