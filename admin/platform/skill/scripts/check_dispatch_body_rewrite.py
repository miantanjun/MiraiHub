#!/usr/bin/env python
"""dispatch 改写 `model` 的正确性 + 耗时自检。

## 为什么单独一个脚本

`_replace_model` 从「整段 loads/dumps」改成「字节级拼接」，正确性风险集中在
三类 body 上，且**都不会报错**、只会打到错的地方：

  1. 用户消息正文里本来就写着 `"model": "..."`（排障日志、代码片段、文档）
     —— 盲搜会改到用户内容里，上游看到的是被篡改的 prompt；
  2. 反向转义 / 非 ASCII 的模型名 —— 拼出来的字节必须是合法 JSON 字符串；
  3. `model` 不是第一个键（`messages` 在前）—— 必须退回整段解析，
     而不是「找不到就当没事」把映射悄悄跳过（症状：上游 400 模型不存在）。

耗时那半边同样是不可见故障：2026-12-08 17:11 事件循环被按住 3.4 秒，
主线程栈就是 `dispatch.py:2167 -> _replace_model -> json.loads`。
所以这里除了断言还会**跑一次对比基准**，把「原来多少 ms / 现在多少 ms」
打出来 —— 回归时数字自己会说话。

## 用法

    python admin/platform/skill/scripts/check_dispatch_body_rewrite.py
    python admin/platform/skill/scripts/check_dispatch_body_rewrite.py -v
    python admin/platform/skill/scripts/check_dispatch_body_rewrite.py --no-bench

退出码：0 全过 / 1 有断言失败 / 2 环境不全。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_here = os.path.abspath(os.path.dirname(__file__))
_root = _here
for _ in range(6):
    if os.path.isfile(os.path.join(_root, "admin", "__init__.py")):
        break
    _root = os.path.dirname(_root)
sys.path.insert(0, _root)

PASS = 0
FAIL = 0
FAILED: list[str] = []
VERBOSE = False


def ok(name: str, detail: str = "") -> None:
    global PASS
    PASS += 1
    print("  [PASS] %s%s" % (name, ("  " + detail) if VERBOSE and detail else ""))


def bad(name: str, detail: str) -> None:
    global FAIL
    FAIL += 1
    FAILED.append("%s — %s" % (name, detail))
    print("  [FAIL] %s\n         %s" % (name, detail.replace("\n", "\n         ")))


def check(name: str, fn) -> None:
    try:
        detail = fn()
        ok(name, detail if isinstance(detail, str) else "")
    except AssertionError as exc:
        bad(name, str(exc) or "断言失败")
    except Exception as exc:  # noqa: BLE001
        bad(name, "%s: %s" % (type(exc).__name__, exc))
        if VERBOSE:
            traceback.print_exc()


def _assert(cond: bool, message: str) -> None:
    if not cond:
        raise AssertionError(message)


def old_replace_model(body: bytes, mapped: str) -> bytes:
    """改造前的实现，只用于对比基准与「两种实现结果必须一致」的断言。"""
    if not body or not mapped:
        return body
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict) or payload.get("model") == mapped:
            return body
        payload["model"] = mapped
        return json.dumps(payload, ensure_ascii=False).encode()
    except (ValueError, UnicodeDecodeError):
        return body


def big_body(messages: int = 6, blob: int = 2_000_000) -> bytes:
    """造一份接近真实的超大 body：model 在第一个键 + 多段长消息。"""
    return json.dumps({
        "model": "deepseek-v4.1-flash-marvis",
        "stream": True,
        "messages": [
            {"role": "developer", "content": "P" * blob},
            {"role": "user", "content": "U" * blob},
            {"role": "assistant", "content": "A" * blob},
            {"role": "tool", "content": "T" * blob},
        ] + [{"role": "user", "content": "more %d" % i} for i in range(messages)],
    }, ensure_ascii=False).encode()


def main() -> int:
    global VERBOSE
    parser = argparse.ArgumentParser()
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--no-bench", action="store_true")
    args = parser.parse_args()
    VERBOSE = args.verbose

    try:
        from admin.platform import dispatch as d
    except Exception as exc:  # noqa: BLE001
        print("导入失败，环境不完整：%s: %s" % (type(exc).__name__, exc))
        return 2

    print("\n1. 顶层 model 定位（不许改到用户内容里）")

    def case_nested_string():
        """用户正文里写着 `"model": "evil"`：只许改顶层那个。"""
        body = json.dumps({
            "model": "a",
            "messages": [{"role": "user",
                          "content": 'log: {"model": "evil", "x": 1}'}],
        }).encode()
        out = json.loads(d._replace_model(body, "b"))
        _assert(out["model"] == "b", "顶层 model 没改成 b，实得 %r" % out["model"])
        _assert(out["messages"][0]["content"].endswith('"x": 1}'),
                "用户内容被改坏了：%r" % out["messages"][0]["content"])
        return "顶层改、正文不动"

    check("正文里的 \"model\" 不被误伤", case_nested_string)

    def case_model_first_after_ws():
        body = b'  \n{ "stream" : true , "model" : "a" , "n" : 1 }'
        out = json.loads(d._replace_model(body, "b"))
        _assert(out == {"stream": True, "model": "b", "n": 1},
                "解析结果 %r" % (out,))
        return "空白/逗号/顺序都对"

    check("空白与键顺序不影响定位", case_model_first_after_ws)

    def case_late_model():
        """`messages` 在前（容器值）：必须退回整段解析，而不是放弃映射。"""
        body = json.dumps({
            "messages": [{"role": "user", "content": "y" * 20_000}],
            "model": "glm-5.3-flash-loomy",
        }).encode()
        out = json.loads(d._replace_model(body, "GLM-5.3-Flash"))
        _assert(out["model"] == "GLM-5.3-Flash", "没映射上，实得 %r" % out["model"])
        _assert(len(out["messages"][0]["content"]) == 20_000, "内容被截断")
        return "容器在前 → 兜底解析"

    check("model 在容器之后 → 兜底仍生效", case_late_model)

    print("\n2. 改写结果必须是合法 JSON、且只动 model 那一段")

    def case_identity():
        body = big_body(messages=1, blob=1000)
        same = d._replace_model(body, "deepseek-v4.1-flash-marvis")
        _assert(same is body, "已是目标名时必须原样返回同一个对象（别白白复制）")
        return "no-op 走 identity"

    check("已是目标名 → 原样返回", case_identity)

    def case_escaped_target():
        """目标名带反斜杠 / 引号 / 中文：拼出来必须还是合法 JSON。"""
        body = json.dumps({"model": "a", "messages": []}).encode()
        for target in ('we"ird', "back\\slash", "模型-中文", "a\tb"):
            out = json.loads(d._replace_model(body, target))
            _assert(out["model"] == target,
                    "目标 %r 改写后是 %r" % (target, out["model"]))
        return "4 种特殊字符"

    check("特殊字符目标名可逆", case_escaped_target)

    def case_same_bytes():
        """模型名长度不同时，前后字节必须一字不差。"""
        body = b'{"model":"x","messages":[{"role":"user","content":"hi"}]}'
        out = d._replace_model(body, "a-much-longer-model-id")
        payload = json.loads(out)
        _assert(payload["messages"][0]["content"] == "hi", "尾部内容丢了")
        _assert(out.startswith(b'{"model":"a-much-longer-model-id",'),
                "前缀不对：%r" % out[:60])
        return "变长替换无损"

    check("变长替换不动其它字节", case_same_bytes)

    def case_invalid_json():
        """非 JSON（表单 / 纯文本）不能被当 JSON 改坏。"""
        for junk in (b"model=a&x=1", b"\xff\xfe\x00bad", b"[]", b"{}",
                     b'{"model": "a"'):
            out = d._replace_model(junk, "b")
            _assert(isinstance(out, bytes), "返回类型不是 bytes")
            if junk.startswith(b"model=") or junk.startswith(b"\xff"):
                _assert(out == junk, "非 JSON 被改动了：%r -> %r" % (junk, out))
        return "5 种畸形输入"

    check("非 JSON / 残缺 body 不改坏", case_invalid_json)

    def case_object_returned_when_no_model():
        body = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()
        out = d._replace_model(body, "b")
        _assert(out.startswith(b'{"messages"'), "无 model 时不该插字段：%r" % out[:40])
        return "无 model → 原样"

    check("body 里没有 model → 不动", case_object_returned_when_no_model)

    print("\n3. 与旧实现结果一致性（真实形态 × 多目标）")

    def case_equiv():
        shapes = [
            {"model": "deepseek-v4.1-flash", "stream": True,
             "messages": [{"role": "user", "content": "hi"}]},
            {"model": "glm-5.3-flash", "messages": [], "temperature": 0.7,
             "metadata": {"model": "nested", "n": [1, 2, {"model": "deep"}]}},
            {"stream": False, "model": "sn-deepseek-v4-1-flash-1017-raccoon",
             "messages": [{"role": "tool", "content": "x" * 5000}]},
        ]
        targets = ["DeepSeek-V4.1-Flash", "deepseek-v4.1-flash", ""]
        for shape in shapes:
            raw = json.dumps(shape, ensure_ascii=False).encode()
            for target in targets:
                if not target:
                    continue
                new = d._replace_model(raw, target)
                old = old_replace_model(raw, target)
                _assert(json.loads(new) == json.loads(old),
                        "结果不一致：target=%r\n new=%r\n old=%r"
                        % (target, new[:80], old[:80]))
        return "%d 组" % (len(shapes) * (len(targets) - 1))

    check("新旧实现结果等价", case_equiv)

    if args.no_bench:
        print("\n(已跳过基准)")
        return _summary()

    print("\n4. 耗时对比（8MB body，单次调用）")

    body = big_body(blob=2_000_000)      # ≈ 8 MB
    print("  body 体积：%.1f MB" % (len(body) / 1048576.0))

    def bench(fn, times: int = 5) -> float:
        best = float("inf")
        for _ in range(times):
            t0 = time.perf_counter()
            fn()
            best = min(best, time.perf_counter() - t0)
        return best

    try:
        old_cost = bench(lambda: old_replace_model(body, "DeepSeek-V4.1-Flash"))

        def cold_new():
            # 单槽缓存会命中上一次的结果，基准必须**冷启动**：
            # 我们要量的是「真要拼一次」的成本，不是缓存命中。
            d._rewrite_memo = None
            d._replace_model(body, "DeepSeek-V4.1-Flash")

        new_cost = bench(cold_new)
        ratio = old_cost / new_cost if new_cost else float("inf")
        print("  旧实现 loads+dumps：%7.1f ms" % (old_cost * 1000))
        print("  新实现 字节拼接  ：%7.1f ms（冷启动，含整段 memcpy）"
              % (new_cost * 1000))
        print("  倍数：%.0fx" % ratio)
        print("  8MB 的一次 memcpy 本身就要 ~10 ms（Windows 堆分配 + 拷贝），")
        print("  所以这个数已经贴着物理下限；重复调用由单槽缓存吃掉。")
        check("字节拼接 ≥ 5x 快于整段解析", lambda: (
            _assert(ratio >= 5.0,
                    "只快 %.1fx（旧 %.1f ms / 新 %.1f ms）—— 热路径优化失效"
                    % (ratio, old_cost * 1000, new_cost * 1000))
            or "%.0fx" % ratio))
        check("单次（冷）≤ 20 ms", lambda: (
            _assert(new_cost <= 0.020,
                    "单次 %.1f ms，仍会拖慢首字" % (new_cost * 1000))
            or "%.1f ms" % (new_cost * 1000)))
    except Exception as exc:  # noqa: BLE001
        bad("基准", "%s: %s" % (type(exc).__name__, exc))

    print("\n5. 一次请求内的放大效应（原来 5 次 × 整段解析）")

    def case_same_target_free():
        """同一对 (body, 目标名) 重复改写必须命中缓存，不能重复 memcpy。"""
        body_a = big_body(blob=2_000_000)
        first = d._replace_model(body_a, "DeepSeek-V4.1-Flash")
        t0 = time.perf_counter()
        for _ in range(4):
            again = d._replace_model(body_a, "DeepSeek-V4.1-Flash")
            _assert(again == first, "重复改写结果不一致")
        spent = time.perf_counter() - t0
        _assert(spent <= 0.005,
                "重复 4 次共 %.1f ms —— 单槽缓存没命中" % (spent * 1000))
        return "4 次重复共 %.2f ms" % (spent * 1000)

    check("同 body 同目标重复改写 ≈ 0 ms", case_same_target_free)

    def case_amplified():
        """真实选路：后缀剥离 + 平台映射，两次**不同**目标 —— 各一次 memcpy。"""
        body_a = big_body(blob=2_000_000)
        t0 = time.perf_counter()
        step1 = d._replace_model(body_a, "deepseek-v4.1-flash")
        d._replace_model(step1, "DeepSeek-V4.1-Flash")
        spent = time.perf_counter() - t0
        _assert(spent <= 0.040,
                "两次变换共 %.1f ms（8MB 单次 memcpy 约 10 ms），"
                "说明还在做整段解析" % (spent * 1000))
        return "两次变换共 %.1f ms" % (spent * 1000)

    check("两次不同目标 ≤ 40 ms", case_amplified)

    return _summary()


def _summary() -> int:
    print("\n" + "-" * 64)
    print("通过 %d / 失败 %d" % (PASS, FAIL))
    if FAILED:
        print("\n失败项：")
        for item in FAILED:
            print("  · %s" % item)
        print("\n这些不变量被破坏时**不会报错**，只会改错模型 / 拖死事件循环。")
        return 1
    print("dispatch body 改写：正确性与耗时都成立。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
