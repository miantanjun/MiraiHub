"""企业归属判定：`enterpriseId: "personal"` 是个人版哨兵，不是企业 ID。

2026-12-03 现场（手机号登录的号）：
  * 令牌声明 `enterprise_id` 字面量就是 `"personal"`，`/v2/plugin/accounts`
    也照这个值返回；拿它去问上游回 `403 enterprise not found`；
  * 旧判定「非空即企业」把个人号当企业版 → 积分页显示
    「企业版周期额度 · 2,000」且永远「长期有效」（上游对哨兵号回一个
    `cycleResetTime` 为空的 2000 默认值）；
  * 请求里带 `X-Enterprise-Id: personal` → 对话被回
    `14016 企业尚未激活，请重新购买`。

修法：`type == "personal"` 或 enterpriseId 落在哨兵表里，一律按个人版；
写凭证 / 落库 / 同步时把哨兵归一成空串。
"""
from __future__ import annotations

import json
import time
import unittest

from admin.platform.workbuddy.core import backend as wb_backend
from admin.platform.workbuddy.core import wb_login
from converter import (CredentialManager, is_personal_enterprise_id,
                       normalize_enterprise_id)

FAR_FUTURE = int(time.time() * 1000) + 86400_000


def _cred(account: dict) -> str:
    return json.dumps({
        "account": account,
        "auth": {"accessToken": "a.b.c", "refreshToken": "r",
                 "domain": "www.workbuddy.cn", "expiresAt": FAR_FUTURE},
    })


class SentinelRuleTests(unittest.TestCase):
    def test_sentinel_recognised(self):
        for value in ("personal", "PERSONAL", " personal ", "default",
                      "none", "null", "0", "-"):
            self.assertTrue(is_personal_enterprise_id(value), repr(value))

    def test_empty_is_not_sentinel(self):
        for value in ("", None, "   "):
            self.assertFalse(is_personal_enterprise_id(value), repr(value))

    def test_real_id_not_sentinel(self):
        for value in ("g3c3s019wl4w", "g3j994iu6tc0", "personality"):
            self.assertFalse(is_personal_enterprise_id(value), repr(value))

    def test_normalize(self):
        self.assertEqual(normalize_enterprise_id("personal"), "")
        self.assertEqual(normalize_enterprise_id(" Personal "), "")
        self.assertEqual(normalize_enterprise_id(" g3c3s019wl4w "), "g3c3s019wl4w")
        self.assertEqual(normalize_enterprise_id(None), "")


class IsEnterpriseTests(unittest.TestCase):
    def test_personal_type_wins_over_sentinel(self):
        cm = CredentialManager.from_json(
            _cred({"uid": "u1", "type": "personal", "enterpriseId": "personal"}))
        self.assertFalse(cm.is_enterprise())

    def test_sentinel_without_type(self):
        cm = CredentialManager.from_json(_cred({"uid": "u1", "enterpriseId": "personal"}))
        self.assertFalse(cm.is_enterprise())

    def test_real_enterprise_kept(self):
        cm = CredentialManager.from_json(
            _cred({"uid": "u1", "type": "ultimate", "enterpriseId": "g3c3s019wl4w"}))
        self.assertTrue(cm.is_enterprise())

    def test_plain_personal(self):
        cm = CredentialManager.from_json(_cred({"uid": "u1", "type": "personal"}))
        self.assertFalse(cm.is_enterprise())

    def test_headers_skip_sentinel(self):
        cm = CredentialManager.from_json(
            _cred({"uid": "u1", "type": "personal", "enterpriseId": "personal"}))
        headers = cm.get_headers()
        self.assertNotIn("X-Enterprise-Id", headers)
        self.assertNotIn("X-Tenant-Id", headers)

    def test_headers_keep_real_enterprise(self):
        cm = CredentialManager.from_json(
            _cred({"uid": "u1", "type": "ultimate", "enterpriseId": "g3c3s019wl4w"}))
        headers = cm.get_headers()
        self.assertEqual(headers.get("X-Enterprise-Id"), "g3c3s019wl4w")
        self.assertEqual(headers.get("X-Tenant-Id"), "g3c3s019wl4w")

    def test_path_key_stays_personal(self):
        """模型路径段仍然要落到 `personal`（官方就是这么拼的）。"""
        cm = CredentialManager.from_json(
            _cred({"uid": "u1", "type": "personal", "enterpriseId": "personal"}))
        self.assertEqual(cm._enterprise_path_key(), "personal")

    def test_path_key_real_enterprise(self):
        cm = CredentialManager.from_json(
            _cred({"uid": "u1", "type": "ultimate", "enterpriseId": "g3c3s019wl4w"}))
        self.assertEqual(cm._enterprise_path_key(), "g3c3s019wl4w")

    def test_ensure_enterprise_id_ignores_sentinel(self):
        cm = CredentialManager.from_json(_cred({"uid": "u1", "type": "personal"}))
        cm.ensure_enterprise_id("personal")
        self.assertFalse(cm.is_enterprise())
        self.assertNotIn("enterpriseId", cm._session().get("account") or {})


class WritePathTests(unittest.TestCase):
    TOKEN = {"accessToken": "a.b.c", "refreshToken": "r", "expiresIn": 3600}

    def test_build_credential_drops_sentinel(self):
        raw = wb_login.build_credential_json(
            self.TOKEN, {"uid": "u1", "type": "personal", "enterpriseId": "personal"})
        self.assertNotIn("enterpriseId", json.loads(raw)["account"])

    def test_build_credential_keeps_real(self):
        raw = wb_login.build_credential_json(
            self.TOKEN, {"uid": "u1", "type": "ultimate", "enterpriseId": "g3c3s019wl4w"})
        self.assertEqual(json.loads(raw)["account"]["enterpriseId"], "g3c3s019wl4w")

    def test_parse_auth_meta_drops_sentinel(self):
        meta = wb_backend.parse_auth_meta(
            _cred({"uid": "u1", "enterpriseId": "personal"}))
        self.assertEqual(meta["enterprise_id"], "")

    def test_parse_auth_meta_keeps_real(self):
        meta = wb_backend.parse_auth_meta(
            _cred({"uid": "u1", "enterpriseId": "g3c3s019wl4w"}))
        self.assertEqual(meta["enterprise_id"], "g3c3s019wl4w")


if __name__ == "__main__":
    unittest.main(verbosity=2)
