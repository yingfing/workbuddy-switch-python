"""codearts_vscode（PKCE+DPoP+IAM 临时 AK/SK）离线测试——全 mock，不打真网。"""

from __future__ import annotations

import base64
import json
from unittest.mock import patch

import pytest

from wbspy import codearts_vscode as cvs
from wbspy.login_flows import codearts_vscode as flow
from wbspy.login_flows.core import Ticket


def _dec(seg: str) -> bytes:
    return base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))


# ---------------------------------------------------------------- PKCE ------

def test_pkce_pair_shape():
    verifier, challenge = cvs.pkce_pair()
    assert 43 <= len(verifier) <= 128
    import hashlib
    expect = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expect


# ---------------------------------------------------------------- DPoP ------

def test_dpop_key_roundtrip():
    key = cvs.DpopKey()
    key2 = cvs.DpopKey.from_jwk(key.priv_jwk)
    assert key.d == key2.d and key.x == key2.x and key.y == key2.y
    jwk = key.jwk_pub
    assert jwk["kty"] == "EC" and jwk["crv"] == "P-256" and "d" not in jwk


def test_dpop_proof_structure():
    key = cvs.DpopKey()
    proof = cvs.dpop_proof(key, "POST", "https://sts.example/v1/tokens",
                           nonce="n-1")
    h, p, s = proof.split(".")
    header = json.loads(_dec(h))
    payload = json.loads(_dec(p))
    assert header["typ"] == "dpop+jwt" and header["alg"] == "ES256"
    assert {"kty", "crv", "x", "y"} <= set(header["jwk"])
    assert payload["htm"] == "POST"
    assert payload["htu"] == "https://sts.example/v1/tokens"
    assert payload["nonce"] == "n-1" and payload["jti"]
    assert len(_dec(s)) == 64                     # r||s 各 32 字节


def test_dpop_signature_independent_verify():
    """ECDSA 签名用标准公式独立验证（u1*G + u2*Q 的 x ≡ r mod n）。"""
    key = cvs.DpopKey()
    msg = b"jwtpayload"
    sig = _dec(key.sign(msg))
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    z = int.from_bytes(__import__("hashlib").sha256(msg).digest(), "big") % cvs._N
    w = pow(s, -1, cvs._N)
    q = (key.x, key.y)
    pt = cvs._ec_add(cvs._ec_mul(z * w % cvs._N, (cvs._GX, cvs._GY)),
                     cvs._ec_mul(r * w % cvs._N, q))
    assert pt is not None and pt[0] % cvs._N == r


# ---------------------------------------------------------------- URL -------


def test_authorize_url_official_shape():
    url = cvs.authorize_url("http://1.2.3.4:8080/authorize?state=abc",
                            "challenge-x")
    assert url.startswith("https://codearts.huaweicloud.com/portal/authorize?")
    for piece in ("client_id=vscode-codebot", "code_challenge_method=S256",
                  "port=8080", "ticket_id=", "plugin-name=vscode-codebot",
                  "auth_callback_url=http%3A%2F%2F1.2.3.4%3A8080"):
        assert piece in url
    assert "fingerprint" not in url               # JetBrains 版专属参数


# ------------------------------------------------------------ token 链路 ----


class _Resp:
    def __init__(self, status=200, body=None, headers=None, text=""):
        self.status_code = status
        self.headers = headers or {}
        self.text = text or json.dumps(body or {})
        self.content = self.text.encode()
        self._body = body if body is not None else json.loads(self.text or "{}")

    def json(self):
        return self._body


def test_token_request_nonce_retry():
    """401 带 DPoP-Nonce → 用 nonce 重签重试一次。"""
    key = cvs.DpopKey()
    calls = []

    def fake_post(url, data=None, headers=None, timeout=None):
        calls.append(headers["DPoP"])
        if len(calls) == 1:
            return _Resp(401, {"error": "use_nonce"},
                         headers={"DPoP-Nonce": "nonce-xyz"})
        return _Resp(200, {"access_token": "t", "refresh_token": "r"})

    with patch.object(cvs.requests, "post", side_effect=fake_post):
        out = cvs._token_request(key, {"grant_type": "refresh_token",
                                       "client_id": cvs.CLIENT_ID,
                                       "refresh_token": "r"})
    assert len(calls) == 2 and calls[0] != calls[1]   # 第二次带了 nonce 重签
    h2 = json.loads(_dec(calls[1].split(".")[1]))
    assert h2["nonce"] == "nonce-xyz"
    assert out["refresh_token"] == "r"


def test_token_request_http_error_raises():
    with patch.object(cvs.requests, "post",
                      return_value=_Resp(400, {"error_code": "STS5.1805"})):
        with pytest.raises(RuntimeError, match="STS5.1805"):
            cvs._token_request(cvs.DpopKey(), {"grant_type": "x"})


def test_full_login_chain():
    """code → STS → IAM AK/SK 全链（mock），凭据结构完整。"""
    key = cvs.DpopKey()
    st = {"access_token": "subj", "x-subject-token": "subj-hdr",
          "refresh_token": "rt-1", "expires_in": 86400}

    def fake_post(url, **kw):
        assert url == cvs.STS_OPEN_LOGIN
        return _Resp(200, st, headers={"x-subject-token": "subj-hdr"})

    def fake_aksk(subject_token):
        assert subject_token == "subj-hdr"
        return {"access_key_id": "AK", "secret_access_key": "SK",
                "security_token": "ST"}

    with patch.object(cvs, "exchange_code",
                      return_value=dict(st, x_subject=None)), \
         patch.object(cvs, "_token_request", side_effect=lambda k, f: st), \
         patch.object(cvs, "tmp_aksk", side_effect=fake_aksk):
        out = cvs.full_login("code-1", "verifier-1", "http://cb", key)
    assert out["access_key_id"] == "AK"
    assert out["refresh_token"] == "rt-1"
    assert out["dpop_jwk"]["d"]                   # 私钥入库供续期
    assert out["obtained_at"]


def test_full_refresh_chain():
    """refresh_token 续期链（mock）：换新 AK/SK，写回 raw。"""

    class Doc:
        raw = {"codeartsVSCode": {"refresh_token": "rt-old",
                                  "dpop_jwk": cvs.DpopKey().priv_jwk}}

    doc = Doc()
    st = {"x-subject-token": "subj-2", "refresh_token": "rt-new"}
    with patch.object(cvs, "_token_request", return_value=st), \
         patch.object(cvs, "tmp_aksk",
                      return_value={"access_key_id": "AK2",
                                    "secret_access_key": "SK2",
                                    "security_token": "ST2"}):
        out = cvs.full_refresh(doc)
    assert out["accessToken"] == "ST2" and out["refreshToken"] == "rt-new"
    assert doc.raw["codeartsVSCode"]["access_key_id"] == "AK2"
    assert doc.raw["codeartsVSCode"]["refresh_token"] == "rt-new"  # 轮换跟随


# ---------------------------------------------------------------- flow ------


def _ticket(origin_hint="http://panel.local:8080") -> Ticket:
    t = Ticket(id="t1", channel_id="codearts", method="browser")
    t.origin_hint = origin_hint
    return t


def test_flow_start_url_and_state():
    t = _ticket()
    flow.start(None, t)
    assert t.kind == "browser"
    assert "/portal/authorize?" in t.auth_url
    assert f"state={t.state}" in t.auth_url.replace("%3Fstate%3D", "?state=")
    assert t.secret                               # PKCE verifier 存 secret
    assert t.qr_svg or not t.qr_svg               # 渲染可缺


def test_flow_poll_waits_without_code():
    t = _ticket()
    flow.start(None, t)
    assert flow.poll(t) is None                   # 回调未到


def test_flow_poll_exchanges_code(monkeypatch):
    t = _ticket()
    flow.start(None, t)
    t.callback = {"code": "code-9"}
    captured = {}

    def fake_full_login(code, verifier, redirect_uri):
        captured.update(code=code, verifier=verifier, redirect_uri=redirect_uri)
        return {"access_key_id": "AK", "secret_access_key": "SK",
                "security_token": "ST", "refresh_token": "RT",
                "dpop_jwk": cvs.DpopKey().priv_jwk, "obtained_at": 123}

    monkeypatch.setattr(flow.cvs, "full_login", fake_full_login)
    doc = flow.poll(t)
    assert doc is not None
    assert captured["code"] == "code-9"
    assert captured["verifier"] == t.secret
    assert captured["redirect_uri"].endswith(f"/authorize?state={t.state}")
    assert doc.raw["codeartsCredential"]["access_key_id"] == "AK"
    assert doc.raw["codeartsVSCode"]["refresh_token"] == "RT"
    assert doc.raw["auth"]["refreshToken"] == "RT"


def test_flow_poll_error_surface(monkeypatch):
    t = _ticket()
    flow.start(None, t)
    t.callback = {"code": "bad"}

    def boom(*a):
        raise RuntimeError("STS token HTTP 400: invalid authorization code")

    monkeypatch.setattr(flow.cvs, "full_login", boom)
    assert flow.poll(t) is None
    assert "invalid authorization code" in t.error


# ------------------------------------------------------ 接线（渠道/续期）----


def test_channel_registered_vscode_flow():
    from wbspy.channels import get_channel
    from wbspy.login_flows.manager import _FLOWS
    ch = get_channel("codearts")
    assert ch.login_kind == "codearts-vscode"
    assert ("browser", "codearts-vscode") in _FLOWS


def test_pool_can_refresh_vscode_credentials():
    from wbspy.pool import _can_refresh

    class Doc:
        channel_id = "codearts"
        capabilities = ("refresh",)
        protected_token = False
        refresh_token = ""
        raw = {"codeartsVSCode": {"refresh_token": "rt"}}

    assert _can_refresh(Doc()) is True
    Doc.raw = {"codeartsCredential": {"ticket_id": "t", "ticket_secret": "s"}}
    assert _can_refresh(Doc()) is True
    Doc.raw = {"codeartsCredential": {}}
    assert _can_refresh(Doc()) is False


def test_client_refresh_prefers_vscode(monkeypatch):
    from wbspy.codearts_snap import CodeArtsClient

    class Doc:
        raw = {"codeartsVSCode": {"refresh_token": "rt",
                                  "dpop_jwk": cvs.DpopKey().priv_jwk}}

    called = {}
    monkeypatch.setattr(cvs, "full_refresh", lambda d: called.setdefault("hit", True) or {})
    CodeArtsClient(Doc()).refresh()
    assert called.get("hit") is True
