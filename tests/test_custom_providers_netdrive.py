"""自定义 OpenAI 端点 + WorkBuddy 云盘（NetDrive）客户端离线测试。"""

import sys, os, json, base64, unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wbspy import providers
from wbspy.providers import (add_custom, remove_custom, load_custom,
                             load_providers, CustomProviderError)


class TestCustomProviders(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._patchers = [
            patch.object(providers, "CUSTOM_PATH",
                         Path(self._tmp.name) / "custom-providers.json"),
            patch.object(providers, "load_providers",
                         providers.load_providers.__wrapped__),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        self._tmp.cleanup()
        providers.invalidate()

    def test_add_and_merge(self):
        e = add_custom("中转站A", "https://relay.example.com/v1",
                       "gpt-4o, deepseek-chat", pid="relay-a")
        self.assertEqual(e["id"], "relay-a")
        self.assertEqual([m["id"] for m in e["models"]],
                         ["gpt-4o", "deepseek-chat"])
        self.assertEqual(e["format"], "openai-chat")
        merged = {p["id"] for p in load_providers()}
        self.assertIn("relay-a", merged)
        # 自定义条目带 custom 标记
        row = [p for p in load_providers() if p["id"] == "relay-a"][0]
        self.assertTrue(row.get("custom"))

    def test_auto_id_from_base_url(self):
        e = add_custom("My Relay", "https://api.foo.dev/v1", ["m1"])
        self.assertEqual(e["id"], "my-relay")  # 有名称时名称优先做 slug
        remove_custom(e["id"])

    def test_validation(self):
        with self.assertRaises(CustomProviderError):
            add_custom("x", "ftp://bad", ["m1"])            # baseUrl 协议
        with self.assertRaises(CustomProviderError):
            add_custom("x", "https://ok.example/v1", [])    # 无模型
        with self.assertRaises(CustomProviderError):
            add_custom("x", "https://ok.example/v1", ["m1"],
                       pid="Bad ID!")                       # slug 不合法
        with self.assertRaises(CustomProviderError):
            add_custom("x", "https://ok.example/v1", ["m1"],
                       pid="agnes")                         # 与内置冲突

    def test_remove_and_index_refresh(self):
        add_custom("r", "https://r.example/v1", ["m1"], pid="r-test")
        self.assertTrue(remove_custom("r-test"))
        self.assertFalse(remove_custom("r-test"))           # 二次删除 False
        self.assertNotIn("r-test", {p["id"] for p in load_providers()})

    def test_resolve_route(self):
        from wbspy import aggregate
        add_custom("r2", "https://r2.example/v1", ["m2"], pid="r2")
        row = aggregate.resolve("r2/m2")
        self.assertEqual(row["base_url"], "https://r2.example/v1")
        self.assertEqual(row["format"], "openai-chat")
        remove_custom("r2")

    def test_forward_uses_custom_key(self):
        from wbspy import aggregate
        add_custom("r3", "https://r3.example/v1", ["m3"], pid="r3")
        aggregate.save_key("r3", "sk-test-123")
        captured = {}

        class FakeResp:
            ok = True
            def json(self): return {"choices": []}
            def close(self): pass
            def iter_content(self, **kw): yield b""

        def fake_post(url, headers=None, json=None, **kw):
            captured["url"] = url
            captured["headers"] = headers
            return FakeResp()

        with patch.object(aggregate.requests, "post", side_effect=fake_post):
            out = aggregate.forward_simple("r3/m3", {"messages": []})
        self.assertEqual(captured["url"], "https://r3.example/v1/chat/completions")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer sk-test-123")
        self.assertEqual(out, {"choices": []})
        aggregate.remove_key("r3")
        remove_custom("r3")


# ---------------------------------------------------------------------------
# NetDrive 客户端
# ---------------------------------------------------------------------------

from wbspy.netdrive import NetDriveClient, netdrive_client, UpstreamError


def _fake_doc():
    doc = MagicMock()
    doc.uid = "u1"
    auth = {"consoleToken": "tok-1", "consoleExpiresAt": None}
    doc.raw = {"auth": auth}
    return doc


class TestNetDrive(unittest.TestCase):
    def _client(self, responder):
        c = NetDriveClient(token="tok-1", uid="u1")
        c.http = MagicMock()
        c.http.request.side_effect = responder
        return c

    @staticmethod
    def _resp(payload, status=200):
        r = MagicMock()
        r.status_code = status
        r.ok = status < 400
        r.json.return_value = payload
        r.text = json.dumps(payload)
        return r

    def test_token_cached(self):
        calls = []

        def resp(method, url, **kw):
            calls.append(url)
            return self._resp({"accessToken": "nd-ak-1"})

        c = self._client(resp)
        self.assertEqual(c.drive_token(), "nd-ak-1")
        self.assertEqual(c.drive_token(), "nd-ak-1")   # 走缓存
        self.assertEqual(len(calls), 1)
        self.assertIn("/console/as/netdrive/access-token", calls[0])
        self.assertEqual(c.http.request.call_args.kwargs["headers"]["Authorization"],
                         "Bearer tok-1")

    def test_upload_shape(self):
        def resp(method, url, **kw):
            if "access-token" in url:
                return self._resp({"accessToken": "nd-ak"})
            return self._resp({"fileId": "f1"})

        c = self._client(resp)
        out = c.upload_file("a.txt", b"hello", parent_id="p9")
        self.assertEqual(out, {"fileId": "f1"})
        kw = c.http.request.call_args.kwargs
        self.assertEqual(kw["json"]["fileName"], "a.txt")
        self.assertEqual(kw["json"]["parentId"], "p9")
        self.assertEqual(base64.b64decode(kw["json"]["contentBase64"]), b"hello")

    def test_share_and_jump(self):
        urls = []

        def resp(method, url, **kw):
            urls.append((method, url))
            return self._resp({"ok": 1})

        c = self._client(resp)
        self.assertEqual(c.share("f1", expireDays=7), {"ok": 1})
        self.assertEqual(c.jump_code("/drive"), {"ok": 1})
        self.assertEqual(urls[0], ("POST", "https://www.workbuddy.cn/console/as/netdrive/share"))
        self.assertEqual(urls[1][1].endswith("/console/as/netdrive/issue-jump-code"), True)

    def test_non_json_error(self):
        def resp(method, url, **kw):
            r = MagicMock(); r.status_code = 502; r.ok = False
            r.json.side_effect = ValueError("nope"); r.text = "<html>bad</html>"
            return r

        c = self._client(resp)
        with self.assertRaises(UpstreamError):
            c.drive_token()

    def test_client_requires_console_token(self):
        doc = MagicMock(); doc.uid = "u2"; doc.raw = {"auth": {}}
        with self.assertRaises(UpstreamError):
            netdrive_client(doc=doc)


class TestCleanupEnded(unittest.TestCase):
    """云端对话清理：dry-run 报告 / execute 真删 / 失败隔离 / 自定义状态。"""

    def _agent(self, convs, del_status=204):
        from wbspy.acp_agent import AcpAgent
        doc = MagicMock(); doc.uid = "u1"; doc.raw = {"auth": {"consoleToken": "t"}}
        a = AcpAgent(doc=doc)
        a.http = MagicMock()
        list_resp = MagicMock(); list_resp.status_code = 200
        list_resp.json.return_value = {"data": {"conversations": convs}}
        del_resp = MagicMock(); del_resp.status_code = del_status
        a.http.get.return_value = list_resp
        a.http.delete.return_value = del_resp
        return a

    @staticmethod
    def _c(cid, st):
        return {"id": cid, "status": st}

    def test_dry_run_reports_without_delete(self):
        a = self._agent([self._c("a", "closed"), self._c("b", "running"),
                         self._c("c", "ended")])
        rep = a.cleanup_ended_conversations()
        self.assertEqual(rep["dry_run"], True)
        self.assertEqual(rep["candidates"], ["a", "c"])
        self.assertEqual(rep["deleted"], [])
        a.http.delete.assert_not_called()

    def test_execute_deletes_only_ended(self):
        a = self._agent([self._c("a", "closed"), self._c("b", "running")])
        rep = a.cleanup_ended_conversations(dry_run=False)
        self.assertEqual(rep["deleted"], ["a"])
        a.http.delete.assert_called_once()
        self.assertIn("/conversations/a", a.http.delete.call_args[0][0])

    def test_delete_error_isolated(self):
        a = self._agent([self._c("a", "closed"), self._c("b", "ended")],
                        del_status=403)
        rep = a.cleanup_ended_conversations(dry_run=False)
        self.assertEqual(rep["deleted"], [])
        self.assertEqual(len(rep["errors"]), 2)   # 两个都失败但互不影响

    def test_custom_statuses(self):
        a = self._agent([self._c("a", "closed"), self._c("b", "running")])
        rep = a.cleanup_ended_conversations(statuses=("running",))
        self.assertEqual(rep["candidates"], ["b"])


if __name__ == "__main__":
    unittest.main()
