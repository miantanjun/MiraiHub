"""手机号多账号选择：出现多个账号时**不许**替用户选第一个。

2026-12-03 报障：一个手机号同时挂着个人号与企业号时，OneID 的
`/v1/auth/accounts` 会回「第一个」账号的授权 code，而第一个往往是企业号 ——
用户只做了「手机号登录」，号池里却多了一个企业号：积分页显示
「企业版周期额度」，对话被上游回 14016「企业尚未激活，请重新购买」。

修法：多账号一律停在「等选择」，把候选交给前端弹框；选中后用
`/v1/auth/select_account` 换 code 再继续。
"""
from __future__ import annotations

import json
import threading
import unittest
from unittest.mock import patch

from admin.platform.workbuddy import public_auth as wb_public
from admin.platform.workbuddy.core import wb_login


def _fake_session(**over) -> wb_login.PhoneLoginSession:
    sess = object.__new__(wb_login.PhoneLoginSession)
    sess.sid = "sid-test-0001"
    sess.sms_state_token = "token-1"
    sess.accounts = []
    sess.awaiting_choice = False
    sess.consumed = False
    sess.consumed_at = 0.0
    sess.result_cache = None
    sess.lock = threading.RLock()
    sess.created = 0.0
    sess.mobile = "138****0000"
    sess.country_code = "86"
    for key, value in over.items():
        setattr(sess, key, value)
    return sess


class ChoiceRowsTests(unittest.TestCase):
    def test_rows_hide_account_id_and_keep_order(self):
        rows = wb_login._choice_rows([
            {"account_id": "A1", "nickname": "个人号",
             "account_idps": [{"idp": {"idp_value": "手机 138****0000"}}]},
            {"id": "B2", "nickname": "1500000000000000000"},
            {"nickname": "没有 ID 的账号"},          # 没有 id → 不能选，跳过
        ])
        self.assertEqual([r["index"] for r in rows], [0, 1])
        self.assertEqual([r["name"] for r in rows], ["个人号", "1500000000000000000"])
        self.assertEqual(rows[0]["hint"], "手机 138****0000")
        for row in rows:
            self.assertNotIn("account_id", row)
            self.assertNotIn("A1", str(row))

    def test_numeric_nickname_not_marked_named(self):
        rows = wb_login._choice_rows([{"account_id": "X", "nickname": "1500000000000000000"}])
        self.assertFalse(rows[0]["named"])

    def test_empty_name_falls_back(self):
        rows = wb_login._choice_rows([{"account_id": "abcdef123"}])
        self.assertEqual(rows[0]["name"], "账号 abcdef")


class VerifyNeedsChoiceTests(unittest.TestCase):
    def test_multi_account_stops_without_consuming(self):
        sess = _fake_session()
        choice = {"needs_choice": True,
                  "accounts": [{"index": 0, "name": "个人号", "hint": ""},
                               {"index": 1, "name": "企业号", "hint": "企业微信"}]}
        with patch.object(wb_login, "_verify_sms_locked", return_value=choice):
            out = wb_login.verify_sms(sess, "123456")
        self.assertTrue(out["needs_choice"])
        self.assertEqual(len(out["accounts"]), 2)
        # 关键：没有缓存、没有标消耗 —— 用户选完还能用同一个 state_token 继续
        self.assertIsNone(sess.result_cache)
        self.assertFalse(sess.consumed)

    def test_single_account_completes(self):
        sess = _fake_session()
        done = {"credential": "{}", "meta": {"uid": "u1"}, "raw_token": {}}
        with patch.object(wb_login, "_verify_sms_locked", return_value=done):
            out = wb_login.verify_sms(sess, "123456")
        self.assertEqual(out, done)
        self.assertTrue(sess.consumed)
        self.assertIsNotNone(sess.result_cache)


class SelectAccountTests(unittest.TestCase):
    def _sess(self, accounts) -> wb_login.PhoneLoginSession:
        return _fake_session(accounts=accounts, awaiting_choice=True)

    def test_select_uses_chosen_index(self):
        sess = self._sess([{"account_id": "A"}, {"account_id": "B"}])
        seen = {}

        def fake_select(_sess, account_id):
            seen["account_id"] = account_id
            return "code-B"

        def fake_finish(_sess, code):
            seen["code"] = code
            return {"credential": "{}", "meta": {}, "raw_token": {}}

        with patch.object(wb_login, "_select_oneid_code", fake_select), \
                patch.object(wb_login, "_finish_with_code", fake_finish):
            out = wb_login.select_account(sess, 1)
        self.assertEqual(seen["account_id"], "B")
        self.assertEqual(seen["code"], "code-B")
        self.assertIn("credential", out)
        self.assertTrue(sess.consumed)
        self.assertFalse(sess.awaiting_choice)

    def test_select_rejects_out_of_range(self):
        sess = self._sess([{"account_id": "A"}])
        with self.assertRaises(wb_login.WbLoginError) as ctx:
            wb_login.select_account(sess, 3)
        self.assertEqual(ctx.exception.step, "account_select")

    def test_select_without_pending_choice(self):
        sess = _fake_session()          # awaiting_choice=False
        with self.assertRaises(wb_login.WbLoginError) as ctx:
            wb_login.select_account(sess, 0)
        self.assertIn("没有待选择的账号", ctx.exception.message)

    def test_select_is_idempotent(self):
        sess = self._sess([{"account_id": "A"}])
        cached = {"credential": "{}", "meta": {}, "raw_token": {}}
        sess.result_cache = cached
        self.assertIs(wb_login.select_account(sess, 0), cached)


class FetchAccountsTests(unittest.TestCase):
    def test_accounts_without_id_are_dropped_so_indexes_align(self):
        """没有 id 的条目必须剔掉，否则「点第一个」会落到第二个账号上。"""
        sess = _fake_session()

        class _Resp:
            status_code = 200

        class _Client:
            def get(self, *_a, **_k):
                return _Resp()

        sess.client = _Client()
        payload = {"accounts": [{"id": "A"}, {"nickname": "没有 id"},
                                {"account_id": "B"}], "code": "code-A"}
        with patch.object(wb_login, "_upstream_json", return_value=payload):
            accounts, code = wb_login._fetch_login_accounts(sess)
        self.assertEqual(len(accounts), 2)
        self.assertEqual(accounts[0]["id"], "A")
        self.assertEqual(accounts[1]["account_id"], "B")
        self.assertEqual(code, "code-A")


class SentinelRefreshTests(unittest.TestCase):
    """登录收尾要把「个人版哨兵令牌」刷一遍，否则对话会被回 14016。"""

    def _cred(self, claim: str) -> str:
        return json.dumps({"account": {"uid": "u1"},
                           "auth": {"accessToken": "a.b.c", "refreshToken": "r"}})

    def test_real_enterprise_token_is_left_alone(self):
        cred = self._cred("g3c3s019wl4w")
        with patch.object(wb_login, "_token_claims",
                          return_value={"enterprise_id": "g3c3s019wl4w"}):
            self.assertEqual(wb_login._refresh_personal_sentinel(cred), cred)

    def test_sentinel_token_is_refreshed(self):
        cred = self._cred("personal")
        refreshed = json.dumps({"account": {"uid": "u1"},
                                "auth": {"accessToken": "x.y.z", "refreshToken": "r2"}})
        fake_cm = type("CM", (), {
            "force_refresh": lambda self: None,
            "export_json": lambda self: refreshed,
        })
        with patch.object(wb_login, "_token_claims",
                          return_value={"enterprise_id": "personal"}), \
                patch("converter.CredentialManager.from_json",
                      return_value=fake_cm()):
            self.assertEqual(wb_login._refresh_personal_sentinel(cred), refreshed)

    def test_refresh_failure_keeps_original(self):
        cred = self._cred("personal")

        class _Boom:
            def force_refresh(self):
                raise RuntimeError("network down")

        with patch.object(wb_login, "_token_claims",
                          return_value={"enterprise_id": "personal"}), \
                patch("converter.CredentialManager.from_json", return_value=_Boom()):
            self.assertEqual(wb_login._refresh_personal_sentinel(cred), cred)


class PublicPayloadTests(unittest.TestCase):
    def test_choice_payload_uses_index_as_sec_uid(self):
        payload = wb_public._choice_payload([
            {"index": 0, "name": "个人号", "hint": "手机"},
            {"index": 1, "name": "企业号", "hint": ""},
        ])
        self.assertEqual(payload["status"], "select_account")
        self.assertEqual([a["sec_uid"] for a in payload["accounts"]], ["0", "1"])
        self.assertEqual(payload["accounts"][0]["type"], "手机")
        # 没 hint 时给一句可读的兜底，前端不会显示空白
        self.assertEqual(payload["accounts"][1]["type"], "账号 2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
