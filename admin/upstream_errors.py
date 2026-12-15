"""Keep upstream evidence separate from gateway decisions and client UI text."""
from __future__ import annotations

import json
from pathlib import Path
import re


_MESSAGES = json.loads((Path(__file__).with_name('data') / 'upstream_error_messages.json').read_text(encoding='utf-8'))

#: 带内错误信封的字段名候选（WorkDaddy 补丁 WD-005，对齐 Go v1.11.2 `inband.go`）。
#:
#: 上游除标准 `{"error":{...}}` 外，还会吐**第三种**错误形态：
#:
#:     {"error_code":"InferHub-xxx","error_msg":"模型调用失败"}
#:
#: 特征是 HTTP **200**、无 choices。此前只认 `error` / 裸 `code`，这类帧两个
#: 分支都识别不到 ⇒ 被判成正常帧 ⇒ 客户端拿到空壳、永远等不到 finish_reason、
#: 只能无限重试。Go 侧 2026-11-17 对照确认过这个实案。
#:
#: **只认带 `error` 前缀的键**：裸 `code`/`msg` 在第三方实现里也用于**成功**
#: 回执（`{"code":0,"msg":"ok"}`），收进来会把成功帧误判成错误。
_INBAND_CODE_KEYS = ('error_code', 'errorCode')
_INBAND_MSG_KEYS = ('error_msg', 'error_message', 'errorMsg', 'errorMessage')
#: 视为「无错误」的码值（成功回执 / HTTP OK）。
_OK_CODE_VALUES = ('', '0', '200')


def _inband_code(obj: dict) -> str | None:
    """从带内错误信封里取错误码；不是信封则返回 None。

    门槛（宁漏不误）：标准 `error` 对象存在时让路给既有路径；码值必须非空
    且不是成功码；布尔值不算（`{"error_code":true}` 不是错误码）。
    """
    if not isinstance(obj, dict) or obj.get('error') is not None:
        return None
    for key in _INBAND_CODE_KEYS:
        if key not in obj:
            continue
        value = obj[key]
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            continue
        text = str(value).strip()
        if text not in _OK_CODE_VALUES:
            return text
    return None


class UpstreamError(RuntimeError):
    def __init__(self, context: str, status: int, body: str):
        self.http_status = status
        self.raw_body = body
        self.upstream = error_info(body, status)
        super().__init__(f'{context}: HTTP {status} / {body}')


def error_info(body: str, status: int = 0) -> dict:
    raw = body or ''
    text = raw
    for prefix in ('[estimated] ', '[upstream] '):
        text = text.removeprefix(prefix)
    candidates = [text] + [line[5:].strip() for line in text.splitlines() if line.startswith('data:')]
    # Backend exceptions prefix the actual JSON response with method/path/HTTP.
    if not text.lstrip().startswith(('{', '[')) and not text.startswith(('data:', 'event:')):
        start = text.find('{')
        if start >= 0:
            candidates.append(text[start:])

    def visit(obj, depth=0):
        if not isinstance(obj, dict) or depth > 5 or 'choices' in obj:
            return None
        # WorkDaddy 补丁 WD-005：带内错误信封。必须排在裸 code 判定**之前** ——
        # 这类帧根本没有 `code` 字段，靠下面任何分支都识别不到。
        if _inband_code(obj):
            return obj
        code = obj.get('code')
        if code is not None and not isinstance(code, bool) and str(code) not in ('', '0', '200'):
            return obj
        for key in ('error', 'data'):
            found = visit(obj.get(key), depth + 1)
            if found:
                return found
        if any(isinstance(obj.get(k), str) for k in ('msg', 'message', 'detail', 'details') + _INBAND_MSG_KEYS):
            return obj
        return None

    obj = None
    for candidate in candidates:
        try:
            obj = visit(json.loads(candidate))
        except (ValueError, TypeError):
            continue
        if obj:
            break
    # 错误码：标准 `code` 优先，其次带内信封的 `error_code`。
    code = None
    if obj:
        raw_code = obj.get('code')
        code = str(raw_code) if raw_code is not None else _inband_code(obj)
    if code is None and text.lstrip().startswith('{') and '"choices"' not in text:
        # Legacy cooldown reasons were limited to 255 characters and may end
        # inside a JSON string. Recover only their explicit envelope code.
        codes = re.findall(r'"code"\s*:\s*"?(-?\d+)"?', text)
        code = next((c for c in codes if c not in ('0', '200')), None)
    message = next((obj[k] for k in ('msg', 'message', 'detail', 'details') + _INBAND_MSG_KEYS
                    if isinstance(obj.get(k), str)), None) if obj else None
    display = obj.get('displayMsg') if obj else None
    client = _MESSAGES.get(code or str(status or http_status(raw)), {})
    return {'http_status': status or http_status(raw) or None, 'code': code,
            'message': message, 'display_message': display, 'raw': raw,
            'client_message': client.get('message'), 'client_description': client.get('description')}


def http_status(message: str) -> int:
    # Never mistake a port, retry duration or a business code for HTTP status.
    match = re.search(r'\bHTTP(?:/\d(?:\.\d)?)?\s+(\d{3})\b', message or '', re.I)
    return int(match[1]) if match else 0


def stored_info(value: str, fallback: str = '') -> dict:
    try:
        result = json.loads(value or '')
        if isinstance(result, dict):
            return result
    except (ValueError, TypeError):
        pass
    return error_info(fallback)