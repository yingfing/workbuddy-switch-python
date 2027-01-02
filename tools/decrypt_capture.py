#!/usr/bin/env python3
"""解密 cf-publish 抓包密文（WorkBuddy E2E envelope）。

协议事实（2027-01-02 破解，源码依据 edge-sync/server/index.cjs）：
- 密钥来源：POST /edge-cloud/credentials → data.encryptionKeys / signingKeys
  （频道名 → 32 字节 base64 对称密钥，keyVersion 随 credentials 轮换）
- 加密：AES-256-GCM，key = base64decode(encryptionKeys[频道])，iv 12B，tag 16B
- AAD = utf8(f"{msgId}|{partIndex}|{partTotal}|{keyVersion}")
- 签名：sig = HMAC-SHA256(signingKeys[频道], serializeEnvelopeNoSig(env))
- 明文可再带 deflate 压缩（enc:"deflate"）

用法：
  python3 tools/decrypt_capture.py /tmp/mitm_requests.jsonl [-o out.json]
  （需抓包里含一次 /edge-cloud/credentials 响应；密文与密钥须同轮）
"""
import base64
import json
import sys
import zlib


def _keys_from_capture(path):
    keys = None
    for line in open(path, encoding="utf-8", errors="ignore"):
        try:
            rec = json.loads(line)
        except Exception:
            continue
        url = rec.get("url", "")
        if "/edge-cloud/credentials" in url and keys is None:
            data = json.loads(rec["resp_body"])["data"]
            keys = {k: base64.b64decode(v) for k, v in data["encryptionKeys"].items()}
    return keys


def decrypt_envelope(channel, env, keys, uid):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    base = channel.split("#")[0]
    kname = {"convmsg": f"convmsg:{uid}", "reply": f"reply:#{uid}"}.get(base)
    if kname is None:
        for cn in keys:
            if channel.startswith(cn.split(":")[0]):
                kname = cn
                break
    key = keys[kname]
    iv = base64.b64decode(env["iv"])
    ct = base64.b64decode(env["ciphertext"])
    tag = base64.b64decode(env["tag"])
    aad = f"{env['msgId']}|{env['partIndex']}|{env['partTotal']}|{env['keyVersion']}".encode()
    pt = AESGCM(key).decrypt(iv, ct + tag, aad)
    if env.get("enc") == "deflate":
        pt = zlib.decompress(pt, -15)
    return json.loads(pt.decode("utf-8"))


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    out = None
    if "-o" in sys.argv:
        out = sys.argv[sys.argv.index("-o") + 1]
    path = args[0] if args else "/tmp/mitm_requests.jsonl"
    keys = _keys_from_capture(path)
    if not keys:
        print("抓包里没有 /edge-cloud/credentials 响应，无法解密")
        sys.exit(1)
    uid = next((k.split(":")[-1] for k in keys if k.startswith("convmsg:")), "")
    ok = fail = 0
    rows = []
    for line in open(path, encoding="utf-8", errors="ignore"):
        try:
            rec = json.loads(line)
            if "cf-publish/api/publish" not in rec.get("url", ""):
                continue
            req = json.loads(rec["req_body"])
            row = decrypt_envelope(req["channel"], req["data"], keys, uid)
            rows.append({"ts": rec.get("ts"), "channel": req["channel"], "plain": row})
            ok += 1
        except Exception:
            fail += 1
    print(f"解密成功 {ok} 失败 {fail}")
    if out:
        json.dump(rows, open(out, "w"), ensure_ascii=False)
        print("→", out)
    else:
        for r in rows[-5:]:
            print(json.dumps(r, ensure_ascii=False)[:220])


if __name__ == "__main__":
    main()
