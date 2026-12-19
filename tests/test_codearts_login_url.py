"""codearts 登录 URL 格式：必须与官方 snap_jetbrains 插件实测 URL 一致。"""
import base64
import sys
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse, parse_qs, unquote
sys.path.insert(0, "/workspace/workbuddy-switch-python")

from wbspy.login_flows.codearts import start


class TestLoginUrl(unittest.TestCase):
    def _start(self, origin_hint="http://192.168.1.10:8178"):
        from wbspy.login_flows.core import Ticket
        t = Ticket(id="t1", channel_id="codearts", method="browser",
                   origin_hint=origin_hint)
        start(MagicMock(), t)
        return t

    def test_matches_official_shape(self):
        t = self._start()
        u = urlparse(t.auth_url)
        self.assertEqual(u.netloc, "devcloud.cn-north-4.huaweicloud.com")
        self.assertEqual(u.path, "/doer/login")           # 非 /doer/redirect
        q = parse_qs(u.query)
        for k in ("ticket_id", "theme", "version", "locale", "plugin-name",
                  "plugin-version", "auth_callback_url", "IdeaType",
                  "fingerprint"):
            self.assertIn(k, q, k)
        self.assertEqual(q["theme"][0], "light")
        self.assertEqual(q["version"][0], "2")
        self.assertEqual(q["locale"][0], "zh-cn")
        self.assertEqual(q["plugin-name"][0], "snap_jetbrains")
        self.assertEqual(q["IdeaType"][0], "jetbrains")

    def test_fingerprint_is_b64_of_url_without_itself(self):
        t = self._start()
        fp = unquote(parse_qs(urlparse(t.auth_url).query)["fingerprint"][0])
        decoded = base64.b64decode(fp).decode()
        stripped = t.auth_url.split("&fingerprint=")[0]
        self.assertEqual(decoded, stripped)               # 官方口径逐字符一致

    def test_ticket_material_kept_for_refresh(self):
        t = self._start()
        self.assertTrue(t.state and t.code)               # ticket_id/secret 落库材料
        self.assertEqual(t.origin,
                         "https://snap-access.cn-north-4.myhuaweicloud.com")

    def test_callback_points_to_real_authorize(self):
        """回调必须是面板 /authorize（state 匹配），不是死路 127.0.0.1:0。"""
        t = self._start("http://192.168.1.10:8178")
        from urllib.parse import parse_qs as _q
        cb = _q(urlparse(t.auth_url).query)["auth_callback_url"][0]
        self.assertTrue(cb.startswith("http://192.168.1.10:8178/authorize"), cb)
        self.assertEqual(_q(urlparse(cb).query)["state"][0], t.state)

    def test_callback_fallback_without_origin(self):
        """无面板地址（CLI 场景）：退回官方占位符，走 snap-manager 轮询。"""
        t = self._start("")
        self.assertIn("auth_callback_url=http%3A%2F%2F127.0.0.1%3A0"
                      "%2Fauthentication", t.auth_url)


if __name__ == "__main__":
    unittest.main()
