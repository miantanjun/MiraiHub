"""Opt-in expiring process cache; request content never enters the database.

## 两层（2026-12-01 改）

    envelope  —— **常驻**：方法 / 路径 / UA / 客户端 IP / 脱敏后的请求头。
                 体积 1–2 KB，不写库，只进进程内存。开关关着也能看。
    body      —— **按需**：入站正文 + 每次上游尝试的正文，仍由
                 `LOG_REQUEST_PAYLOAD` 控制。

    为什么拆：UA 是排查「到底哪个客户端打进来的」唯一可靠字段，
    而它只有几百字节；把它和 8 MB 的正文绑在同一个开关上，等于
    「想看 UA 就得先开全量留正文」——开关一关，详情页连客户端是谁都不知道。
    正文才是贵的那部分，所以只留正文受开关管。

    `capture()` 因此变成幂等的：ASGI 中间件先落 envelope，路由层再带
    正文进来补一次，不会产生两份、也不会重复计 `_active_bytes`。

## ⚠ 开关为什么必须每次现读（2026-11-19 修）

    原来这里写的是模块级常量：

        _enabled = bool(settings.LOG_REQUEST_PAYLOAD)   # 导入时读一次

    于是出现一个谁都会踩的坑：控制台「运行配置 → 记录请求载荷」打开、
    `runtime_settings.save()` 也确实把 `settings.LOG_REQUEST_PAYLOAD`
    改成了 True —— **但这个模块的 `_enabled` 还是导入时的 False**，
    因为它是拷贝，不是引用。

    现场表现就是「开关打开了，请求详情还是空的」，而数据库里
    `usage_logs.diagnostic_json` 也一直是 NULL，看着像两条路都坏了。

    现在改成每次 `capture()` / `configure()` 现读 `settings`，
    运行配置改完立刻生效，不用重启。
"""
from collections import OrderedDict
from datetime import datetime, timezone
import json
import codecs
import logging
import re
import threading
import time

from admin.config import settings
from admin.request_metrics import current

logger = logging.getLogger(__name__)

TTL_SECONDS = 3600
MAX_CACHE_BYTES = 64 * 1024 * 1024
#: 条数上限。信封层只有 ~200 B，2000 条 ≈ 400 KB，比原来的 200 条更能覆盖
#: 一个活跃的 1 小时窗口；真正的内存闸门仍是 `MAX_CACHE_BYTES`（正文）。
MAX_ENTRIES = 2000
MAX_RECORD_BYTES = 8 * 1024 * 1024
MAX_HEADER_BYTES = 32 * 1024
_SECRET = re.compile(r'authorization|cookie|token|secret|password|credential|api[-_]?key|auth', re.I)
_lock = threading.RLock()
#: 运行期显式覆盖。`None` = 跟随 `settings.LOG_REQUEST_PAYLOAD`（实时读）。
_override = None
_entries = OrderedDict()
_bytes = 0
_active_bytes = 0
_generation = 0


def _enabled_now() -> bool:
    """当前是否记录载荷。

    优先级：`configure()` 显式设置 → 实时读 `settings`。
    后者是关键：运行配置页改完立刻生效，不再等重启。
    """
    if _override is not None:
        return _override
    try:
        return bool(getattr(settings, "LOG_REQUEST_PAYLOAD", False))
    except Exception:  # noqa: BLE001
        return False


def _prune():
    """删掉已过期条目。

    ## 为什么可以在第一个未过期条目处停下（2026-12-09）

    原来每次都 `list(_entries.items())` 全表遍历 —— 2000 条就是每次读元数据
    扫 2000 行（实测 184.8 µs/次），而真正过期的往往只有 0~2 条。

    可以提前停的依据是一条**不变量**：

        TTL 是固定常量（`TTL_SECONDS`），写入时刻来自单调时钟
        `time.monotonic()`，而 `OrderedDict` 的顺序就是写入顺序
        （重复写同一个 log_id 走 `pop` + 重新 `__setitem__`，
        同样落到队尾）。因此 `expires_i = t_i + T` 随 i 单调不减 ——
        **第一个未过期项之后不可能再有过期项**。

    这条不变量由 `tests/test_payload_cache.py::test_prune_stops_at_first_live_entry`
    与「过期/替换/重写」三个用例钉住；破坏它会让日志详情页读到已删除的正文，
    而不是让它变慢。
    """
    global _bytes
    now = time.monotonic()
    while _entries:
        key = next(iter(_entries))
        expires, _, size = _entries[key]
        if expires > now:
            break
        _bytes -= size
        del _entries[key]


def body_max_bytes() -> int:
    """单请求正文字节上限（0 = 不记正文）。"""
    try:
        mb = max(1, min(8, int(getattr(settings, "PAYLOAD_MAX_MB", 2) or 2)))
    except Exception:  # noqa: BLE001
        mb = 2
    return mb * 1024 * 1024


def body_wanted() -> int:
    """正文是否要记 —— 返回本请求允许缓存的字节数，0 表示不记。

    ASGI 层用它在收包时决定「要不要把字节留下来」，免得开关关着还先把
    8 MB 拼进内存再丢掉。
    """
    return body_max_bytes() if _enabled_now() else 0


def status():
    with _lock:
        _prune()
        return {'enabled': _enabled_now(), 'ttl_seconds': TTL_SECONDS,
                'max_cache_bytes': MAX_CACHE_BYTES, 'max_entries': MAX_ENTRIES,
                'cached_requests': len(_entries), 'cache_bytes': _bytes,
                'active_bytes': _active_bytes, 'record_max_bytes': MAX_RECORD_BYTES,
                'body_max_bytes': max(1, min(8, settings.PAYLOAD_MAX_MB)) * 1024 * 1024,
                'envelope_always': True,
                'storage': 'process_memory', 'restart_clears': True,
                'source': ('runtime override' if _override is not None
                           else 'settings (live)')}



def configure(enabled):
    """显式设置开关。传 None 恢复「跟随 settings」。"""
    global _override
    with _lock:
        _override = None if enabled is None else bool(enabled)
    return status()


def clear():
    """清空缓存。**同时推进代次并清掉中转区**。

    中转区（`_detached`）里躺的是「请求已释放、记账还没落地」的捕获数据。
    如果只清 `_entries`，那些旧正文会在几毫秒后由迟到的 `store()` 重新写回
    —— 用户点完「清空缓存」，刷新一下又看见旧请求，怎么看都像没清掉。
    """
    global _bytes, _generation
    with _lock:
        _entries.clear()
        _bytes = 0
        _generation += 1
        _detached.clear()
    return status()


def safe_headers(headers):
    allowed = {'content-type', 'content-length', 'user-agent', 'accept',
               'accept-encoding', 'x-request-id', 'anthropic-version', 'anthropic-beta'}
    safe = {}
    for key, value in headers.items():
        name = key.lower()
        safe[name] = '[REDACTED]' if _SECRET.search(name) or name not in allowed else value[:2048]
    if len(json.dumps(safe, ensure_ascii=True).encode()) > MAX_HEADER_BYTES:
        return {'_truncated': True}
    return safe


def _body(record, raw):
    global _active_bytes
    budget = record.get('_capture_bytes', 0)
    maximum = min(MAX_RECORD_BYTES-budget,
                  max(1, min(8, settings.PAYLOAD_MAX_MB)) * 1024 * 1024)
    with _lock:
        maximum = max(0, min(maximum, MAX_CACHE_BYTES-_active_bytes))
        size = min(len(raw), maximum)
        _active_bytes += size
        record['_capture_bytes'] = budget + size
    encoding = json.detect_encoding(raw[:4]) if raw else 'utf-8'
    retained = raw[:size]
    truncated = len(raw) > size
    if encoding != 'utf-8':
        retained = retained.decode(encoding, errors='ignore').encode('utf-8')
        truncated = truncated or len(retained) > size
        retained = retained[:size]
    return {'_raw_body': retained, 'body_bytes': len(raw),
            'body_cached_bytes': len(retained), 'body_truncated': truncated}


def capture(headers, raw_body=None):
    """落 envelope（常驻）；`raw_body` 给了且开关打开时再补正文。

    幂等：同一请求重复调用只会补缺，不会覆盖、也不会重复计 `_active_bytes`。
    所以 ASGI 中间件先落 envelope、路由层再带正文补一次，是安全的两段式。
    """
    record = current.get()
    if record is None:
        return
    enabled = _enabled_now()
    with _lock:
        data = record.get('_request_capture')
        if data is None:
            if record.get('_capture_generation') not in (None, _generation):
                return
            record['_capture_generation'] = _generation
            data = {'captured_at': datetime.now(timezone.utc).isoformat(),
                    'envelope_only': True,
                    'ingress': {'headers': safe_headers(headers)},
                    'upstream': [], 'upstream_omitted': 0}
            record['_request_capture'] = data
        record['_capture_enabled'] = enabled
    if enabled and raw_body is not None and 'body_bytes' not in data['ingress']:
        record.setdefault('_capture_generation', _generation)
        data['ingress'].update(_body(record, raw_body))
        data['envelope_only'] = False


def capture_body(raw, total_bytes=None):
    """单独补入站正文（ASGI 层用）。

    `total_bytes` 是原始正文总长：ASGI 层已经按预算裁过一遍，若直接把裁过的
    字节交给 `_body()`，`body_truncated` 会永远算成 False —— 原始大小在这里
    补回来，界面才能如实显示「采集时已截断」。
    """
    record = current.get()
    if record is None:
        return
    data = record.get('_request_capture')
    if data is None or 'body_bytes' in data['ingress']:
        return
    if not _enabled_now():
        return
    info = _body(record, raw or b'')
    if total_bytes is not None and int(total_bytes) > len(raw or b''):
        info['body_bytes'] = int(total_bytes)
        info['body_truncated'] = True
    data['ingress'].update(info)
    data['envelope_only'] = False


def capture_upstream(request):
    """Final serialized HTTPX bytes, without consuming an upload stream.

    envelope（URL / 方法 / 状态码 / 脱敏头）常驻；正文仍受开关管。
    """
    record = current.get()
    data = record.get('_request_capture') if record else None
    if data is None:
        return None
    if len(data['upstream']) >= 12:
        data['upstream_omitted'] += 1
        return None
    enabled = _enabled_now()
    try:
        raw = request.content if enabled else None
    except Exception:
        raw = None
    url = str(request.url.copy_with(query=None, username=None, password=None))
    item = {'attempt': len(data['upstream'])+1, 'method': request.method,
            'url': url, 'query_keys': list(request.url.params.keys()),
            'account_id': record.get('last_account_id'),
            'headers': safe_headers(request.headers), 'dispatch_at': None,
            'http_status': None, 'body_available': raw is not None}
    if raw is not None:
        item.update(_body(record, raw))
    data['upstream'].append(item)
    return item



def store(log_id):
    global _bytes
    record = current.get()
    data = record.get('_request_capture') if record else None
    generation = None
    if data is None and record is not None:
        # 迟到记账：`release()` 已经把捕获转走了，这里取回来。
        picked = _take_detached(record)
        if picked is not None:
            generation, data = picked
    if data is None or not log_id:
        logger.debug('request capture missing for usage %s (record=%s)',
                     log_id, record is not None)
        return
    # Freeze only the small mutable metadata. Body bytes are immutable and
    # shared with the request until cleanup, with no full JSON serialization.
    data = {**data, 'ingress': dict(data['ingress']),
            'upstream': [{**item, 'upload': dict(item.get('upload', {}))}
                         for item in data['upstream']]}
    size = sum(len(part.get('_raw_body', b'')) for part in [data['ingress'], *data['upstream']])
    size += len(json.dumps(_public(data, False), ensure_ascii=False).encode('utf-8'))
    if size > MAX_CACHE_BYTES:
        return
    with _lock:
        # 代次判定必须覆盖**两条**路径：请求内记账与迟到记账。
        # 中转区带的是「落进中转站那一刻的代次」，`clear()` 之后它已经过期，
        # 迟到的 store() 不能把旧正文写回缓存（那等于 clear 没生效）。
        if generation is None:
            generation = record.get('_capture_generation')
        if generation != _generation:
            return
        _prune()
        previous = _entries.pop(log_id, None)
        if previous:
            _bytes -= previous[2]
        while _entries and (_bytes+size > MAX_CACHE_BYTES or len(_entries) >= MAX_ENTRIES):
            _, (_, _, evicted_size) = _entries.popitem(last=False)
            _bytes -= evicted_size
        _entries[log_id] = (time.monotonic()+TTL_SECONDS, data, size)
        _bytes += size


def _part_public(part, include_body):
    result = {key: value for key, value in part.items() if key != '_raw_body'}
    if include_body and '_raw_body' in part:
        result['body'] = part['_raw_body'].decode('utf-8', errors='ignore')
    return result


def _public(data, include_bodies):
    return {**data, 'ingress': _part_public(data['ingress'], include_bodies),
            'upstream': [_part_public(item, include_bodies) for item in data['upstream']]}


def _cached(log_id):
    with _lock:
        _prune()
        entry = _entries.get(log_id)
        return entry[1] if entry else None


def get(log_id, include_bodies=True):
    data = _cached(log_id)
    return _public(data, include_bodies) if data is not None else None


def body_page(log_id, part, offset=0, limit=65536):
    data = _cached(log_id)
    if data is None:
        return None
    if part == 'ingress':
        selected = data['ingress']
    elif part.startswith('upstream:') and part[9:].isdigit():
        index = int(part[9:])
        if index >= len(data['upstream']):
            return None
        selected = data['upstream'][index]
    else:
        return None
    raw = selected.get('_raw_body')
    if raw is None:
        return None
    offset = min(max(0, offset), len(raw))
    end = min(len(raw), offset + min(65536, max(4, limit)))
    decoder = codecs.getincrementaldecoder('utf-8')(errors='ignore')
    text = decoder.decode(raw[offset:end], final=end == len(raw))
    next_offset = end - len(decoder.getstate()[0])
    return {'text': text, 'offset': offset, 'next_offset': next_offset,
            'has_more': next_offset < len(raw), 'cached_bytes': len(raw),
            'body_bytes': selected.get('body_bytes'), 'body_truncated': selected.get('body_truncated', False)}


#: 迟到记账的中转站：请求上下文已经拆掉、记账才跑完时，捕获数据先存这里。
#:
#: 为什么需要它：流式响应的记账走 `asyncio.shield(asyncio.to_thread(_bill, …))`
#: （见 marvis `_bill_async` 的注释）—— **故意** 让记账在客户端断开/取消之后
#: 仍然跑完。代价是它可能晚于中间件 `finally` 里的 `release()`，而 `release()`
#: 会把 `_request_capture` 从 record 上摘掉，于是 `store()` 拿到 None，
#: 详情页永远「没有可用的内存请求缓存」。实测就是这个原因。
#:
#: 键用 `record['id']`（uuid hex）而不是 `id(record)`：后者在对象回收后会被复用。
#: 上限 8 条：正常记账在释放前就完成了，这里只兜「取消后才落地」的尾巴。
_DETACHED_MAX = 8
_detached = OrderedDict()


def _detach(record, data, generation):
    key = record.get('id') if isinstance(record, dict) else None
    if not key:
        return
    with _lock:
        _detached[key] = (generation, data)
        while len(_detached) > _DETACHED_MAX:
            _detached.popitem(last=False)


def _take_detached(record):
    """取回中转区的捕获：`(代次, data)`，没有就 `None`。"""
    key = record.get('id') if isinstance(record, dict) else None
    if not key:
        return None
    with _lock:
        return _detached.pop(key, None)


def release(record):
    global _active_bytes
    generation = record.get('_capture_generation')
    with _lock:
        _active_bytes = max(0, _active_bytes-record.pop('_capture_bytes', 0))
    data = record.pop('_request_capture', None)
    if data is not None:
        # 记账可能还没跑（取消/断开时 `asyncio.shield` 让它在后台继续），
        # 所以不能就地丢掉 —— 转存到中转站，`store()` 迟到时还能取到。
        # 代次一起带走：中转站里的数据必须知道自己属于哪一代。
        _detach(record, data, generation)
    record.pop('_capture_enabled', None)
    record.pop('_capture_generation', None)