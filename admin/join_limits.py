"""Bound the public registration entry **without** letting one client lock it.

## 2026-12-02 报障与历史

`/join` 的现象是「群里发出去让大家接码，只要有一个人卡住，其他人就一个
都接不了」。原来的实现是一把**进程级全局计数**：

    busy = self._active >= limit     ->   503 join_capacity

四个名额，谁先占满谁就把整个公开入口锁死：

* 一个人开 4 个并发请求（其中 3 个卡在上游等短信回执）→ 别人全 503；
* `/api/join/official/poll` 是 2.5 秒一拍的轮询，也吃同一个名额，
  两三个页面开着就能把名额吃干净；
* 命中即 503，没有排队 —— 用户看到的就是「点了没反应」。

## 现在的语义（四层，从内到外）

1. **每客户端名额**（`JOIN_MAX_PER_CLIENT`，默认 3）：单个 IP 最多占 3 个，
   占不满全局，别人永远有位置；
2. **全局名额**（`JOIN_MAX_CONCURRENT`，默认 8）：保护 anyio 线程池
   —— 这些端点是同步 `def`，每个请求占一个线程；
3. **有界排队**（`JOIN_ADMIT_WAIT`，默认 8 秒）：名额瞬间用完时先等，
   等到就正常走，等不到才 503。瞬时尖峰不再等于「入口坏了」；
4. **轮询单独处理**：`/api/join/official/poll` 不占业务名额（它便宜、
   每客户端只有一拍在途），只在业务名额满时回 `busy`，让前端显示排队。

三项都能在后台「运行配置」里实时改，改完无需重启。

覆盖范围：`/api/join/*`（历史自助端）与 `/api/open/{platform}/*`（当前 `/join`
页真正在用的聚合入口，见 `admin/ui/src/join/useJoin.ts`）。`/api/open/admin/*`
是后台管理端点，不受此限。
"""
from __future__ import annotations

import asyncio
import threading
import time

from starlette.requests import Request
from starlette.responses import JSONResponse

from admin.client_ip import request_ip
from admin.config import settings

_POLL_PATH = '/api/join/official/poll'
_JOIN_PATHS = {
    '/api/join/start',
    '/api/join/send',
    '/api/join/verify',
    '/api/join/official/start',
    _POLL_PATH,
}
#: `/join` 页面现在真正调的是多平台聚合入口 `/api/open/{platform}/*`
#: （见 admin/ui/src/join/useJoin.ts）。它们是同步 `def`，一样占线程，
#: 所以同样受准入保护；`/api/open/admin/*` 是后台管理端点，排除。
_OPEN_PREFIX = '/api/open/'
_OPEN_ADMIN_PREFIX = '/api/open/admin'

#: 排队期间的重试间隔（秒）。够短（不拖延迟）又够长（不打空转）。
_POLL_TICK = 0.05


def _guarded(path: str) -> bool:
    """这条 POST 要不要吃业务名额。"""
    if path in _JOIN_PATHS:
        return True
    return path.startswith(_OPEN_PREFIX) and not path.startswith(_OPEN_ADMIN_PREFIX)


def _client_key(scope) -> str:
    """取准入用的客户端标识。用 `request_ip` 而不是直连地址：
    反代后面所有请求的对端都是 127.0.0.1，按它分组等于没有分组。"""
    try:
        return request_ip(Request(scope))
    except Exception:  # noqa: BLE001 - 取不到就退化成直连地址
        client = scope.get('client')
        return str(client[0]) if client else 'unknown'


class JoinAdmissionMiddleware:
    def __init__(self, app, max_active=4, per_client=None, wait=None, live=False):
        self.app = app
        self.max_active = max(1, int(max_active))
        #: None = 不做每客户端限制（只保留全局，兼容老调用方与单测）。
        self.per_client = None if per_client is None else max(1, int(per_client))
        #: None = 用 `wait` 的默认 0；显式给值则固定（单测用）。
        self.wait = None if wait is None else max(0.0, float(wait))
        #: True = 每次请求实时读后台「运行配置」（生产注册时传 True）；
        #: False = 只用构造参数（单测用，不受部署 .env / 面板覆盖影响）。
        self.live = bool(live)
        self._lock = threading.Lock()
        self._active = 0
        self._by_client: dict[str, int] = {}

    # -- 阈值：live 时实时读配置 -----------------------------------------

    def _limit(self) -> int:
        if not self.live:
            return self.max_active
        try:
            return max(1, int(getattr(settings, "JOIN_MAX_CONCURRENT", self.max_active)))
        except (TypeError, ValueError):
            return self.max_active

    def _per_client_limit(self) -> int | None:
        if self.per_client is None:
            return None
        if not self.live:
            return self.per_client
        try:
            return max(1, int(getattr(settings, "JOIN_MAX_PER_CLIENT", self.per_client)))
        except (TypeError, ValueError):
            return self.per_client

    def _wait(self) -> float:
        if self.wait is not None:
            return self.wait
        if not self.live:
            return 0.0
        try:
            return max(0.0, float(getattr(settings, "JOIN_ADMIT_WAIT", 8.0)))
        except (TypeError, ValueError):
            return 8.0

    # -- 主流程 ---------------------------------------------------------

    async def __call__(self, scope, receive, send):
        if (scope.get('type') != 'http' or scope.get('method', '').upper() != 'POST'
                or not _guarded(scope.get('path') or '')):
            return await self.app(scope, receive, send)

        limit = self._limit()

        # 轮询：不占业务名额，只在名额满时回 busy（前端据此显示「排队中」）。
        if scope.get('path') == _POLL_PATH:
            with self._lock:
                saturated = self._active >= limit
            if saturated:
                return await self._busy(scope, receive, send, poll=True)
            return await self.app(scope, receive, send)

        key = _client_key(scope)
        per_client = self._per_client_limit()
        deadline = time.monotonic() + self._wait()
        while True:
            with self._lock:
                mine = self._by_client.get(key, 0)
                if self._active < limit and (per_client is None or mine < per_client):
                    self._active += 1
                    self._by_client[key] = mine + 1
                    break
            if time.monotonic() >= deadline:
                return await self._busy(scope, receive, send, poll=False)
            await asyncio.sleep(_POLL_TICK)
        try:
            return await self.app(scope, receive, send)
        finally:
            with self._lock:
                self._active = max(0, self._active - 1)
                left = self._by_client.get(key, 0) - 1
                if left > 0:
                    self._by_client[key] = left
                else:
                    self._by_client.pop(key, None)

    async def _busy(self, scope, receive, send, *, poll: bool):
        body = ({'done': False, 'busy': True} if poll
                else {'detail': {'message': '注册请求较多，请稍后重试',
                                 'step': 'busy', 'reason': 'join_capacity'}})
        response = JSONResponse(body, status_code=200 if poll else 503,
                                headers={'Retry-After': '3'})
        return await response(scope, receive, send)
