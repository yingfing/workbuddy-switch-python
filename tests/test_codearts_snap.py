"""codearts snap 通道离线测试：签名确定性 + 签到四步 + ticket 续期。"""
import sys, unittest, hashlib, hmac as _hmac
from unittest.mock import patch, MagicMock
# 仓库根目录（相对本文件），不要指向别的检出

from wbspy.codearts_snap import (snap_signed_headers, snap_call, checkin_snap,
                                 refresh_ticket, CodeArtsClient)
from wbspy.document import Document

CRED = {"access_key_id": "AKTEST", "secret_access_key": "SKTEST",
        "security_token": "st-abc"}


def _doc(cred_extra=None):
    cred = dict(CRED, **(cred_extra or {}))
    return Document(raw={"channel": "codearts", "codeartsCredential": cred,
                         "account": {"uid": "ca-1"}},
                    uid="ca-1", token="st")


class TestSigning(unittest.TestCase):
    def test_headers_shape(self):
        h = snap_signed_headers(CRED, "GET", "https://x.example/v1/ops?a=2&b=1", b"")
        self.assertIn("Access=AKTEST", h["Authorization"])
        self.assertIn("SignedHeaders=host;x-sdk-date;x-security-token",
                      h["Authorization"])
        self.assertEqual(h["X-Security-Token"], "st-abc")

    def test_signature_reproducible(self):
        # 同输入两次签名只差时间戳 → 固定时间戳后必须逐字节一致
        import wbspy.codearts_snap as m
        from datetime import datetime as _real_dt
        class FakeDT:
            @staticmethod
            def now(tz): return _real_dt(2026, 12, 6, 8, 0, 0, tzinfo=tz)
        with patch.object(m, "datetime", FakeDT):
            a = snap_signed_headers(CRED, "POST", "https://x.example/v1/ops/claim",
                                    b'{"a":1}', traceid="fixed")["Authorization"]
            b = snap_signed_headers(CRED, "POST", "https://x.example/v1/ops/claim",
                                    b'{"a":1}', traceid="fixed")["Authorization"]
        self.assertEqual(a, b)
        # 手工复核 HMAC
        import hashlib, hmac
        canonical = ('POST\n/v1/ops/claim/\n\nhost:x.example\n'
                     # 官方签名器 canonical URI 强制补尾斜杠
                     'x-sdk-date:20261206T080000Z\nx-security-token:st-abc\n\n'
                     'host;x-sdk-date;x-security-token\n'
                     + hashlib.sha256(b'{"a":1}').hexdigest())
        sts = "SDK-HMAC-SHA256\n20261206T080000Z\n" + hashlib.sha256(
            canonical.encode()).hexdigest()
        expect = hmac.new(b"SKTEST", sts.encode(), hashlib.sha256).hexdigest()
        self.assertIn(f"Signature={expect}", a)


class TestCheckin(unittest.TestCase):
    def test_inactive_package(self):
        with patch("wbspy.codearts_snap.snap_call",
                   MagicMock(return_value={"data": {"is_credit_package": False}})):
            out = checkin_snap(_doc())
        self.assertEqual(out["kind"], "inactive")

    def test_full_flow(self):
        def fake_call(cred, method, url, body=None, timeout=20):
            if "package" in url:
                return {"data": {"is_credit_package": True}}
            if "delivery" in url:
                return {"deliveries": [{"type": "USER_LOGIN", "campaignId": "C1"}]}
            if url.endswith("/claim"):
                return {"data": {"id": "D9"}}
            return {}
        with patch("wbspy.codearts_snap.snap_call", fake_call):
            out = checkin_snap(_doc())
        self.assertEqual(out["kind"], "claimed")

    def test_no_ak_raises(self):
        with self.assertRaises(RuntimeError):
            checkin_snap(Document(raw={}, uid="x", token="t"))


class TestRefresh(unittest.TestCase):
    def test_refresh_updates_cred(self):
        resp = MagicMock(ok=True)
        resp.json.return_value = {"credential": {
            "access": "AK2", "secret": "SK2", "securitytoken": "st2",
            "expires_at": "2026-12-06T10:00:00Z"}}
        with patch("wbspy.codearts_snap.requests.get", MagicMock(return_value=resp)):
            doc = _doc({"ticket_id": "T", "ticket_secret": "S"})
            auth = refresh_ticket(doc)
        self.assertEqual(auth["accessToken"], "st2")
        cred = doc.raw["codeartsCredential"]
        self.assertEqual(cred["access_key_id"], "AK2")
        self.assertIn("refreshed_at", cred)

    def test_refresh_requires_ticket_material(self):
        with self.assertRaises(RuntimeError):
            refresh_ticket(_doc())

    def test_client_routing_refresh(self):
        c = CodeArtsClient(_doc({"ticket_id": "T", "ticket_secret": "S"}))
        self.assertTrue(callable(c.refresh))


if __name__ == "__main__":
    unittest.main()
