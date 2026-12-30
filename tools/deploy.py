#!/usr/bin/env python3
"""Deploy the reud-net Worker (static assets) to Cloudflare via the REST API.

Auth: uses the custom.cloudflare surrogate when run on Muse's VM
(the real token never appears in arguments, files, or output).
Falls back to the CF_API_TOKEN environment variable elsewhere.

Steps (same flow wrangler uses for Workers Static Assets):
  build asset manifest -> assets-upload-session -> upload missing buckets
  -> PUT worker script with the ASSETS binding.
Routes and DNS are managed separately (see README).
"""
import base64, json, mimetypes, os, sys, urllib.request, urllib.error, uuid

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
try:
    from dynamic_credentials import add_surrogate_to_request
except Exception:
    add_surrogate_to_request = None
from blake3 import blake3

ACCOUNT_ID = "0b8d291655c5e6586976b137756c9c42"
SCRIPT_NAME = "niimblue-reud-net"
API = "https://api.cloudflare.com/client/v4"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _apply_auth(req, surrogate):
    if req.has_header("Authorization"):
        return
    token = os.environ.get("CF_API_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    elif surrogate and add_surrogate_to_request is not None:
        add_surrogate_to_request(req, "custom.cloudflare", allowed_hosts=["api.cloudflare.com"])
    elif surrogate:
        raise RuntimeError("No Cloudflare auth available (set CF_API_TOKEN)")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def api_json(method, path, body=None, surrogate=True, extra_headers=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
    _apply_auth(req, surrogate)
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=120) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {e.read().decode()[:800]}")


def api_multipart(path, parts, surrogate=True, extra_headers=None):
    boundary = "----reudnet" + uuid.uuid4().hex
    body = b""
    for name, filename, ctype, content in parts:
        body += f"--{boundary}\r\n".encode()
        disp = f'Content-Disposition: form-data; name="{name}"'
        if filename is not None:
            disp += f'; filename="{filename}"'
        body += disp.encode() + b"\r\n"
        if ctype:
            body += f"Content-Type: {ctype}\r\n".encode()
        body += b"\r\n" + content + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    if extra_headers:
        headers.update(extra_headers)
    method = "PUT" if "scripts/" in path and "upload" not in path else "POST"
    req = urllib.request.Request(API + path, data=body, method=method, headers=headers)
    _apply_auth(req, surrogate)
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=300) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{path} -> HTTP {e.code}: {e.read().decode()[:800]}")


def build_manifest(dist):
    manifest, files = {}, {}
    for root, _dirs, names in os.walk(dist):
        for name in names:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, dist).replace(os.sep, "/")
            raw = open(full, "rb").read()
            b64 = base64.b64encode(raw).decode()
            ext = os.path.splitext(name)[1].lstrip(".")
            h = blake3((b64 + ext).encode()).hexdigest()[:32]
            manifest["/" + rel] = {"hash": h, "size": len(raw)}
            files[h] = (rel, b64)
    return manifest, files


def main():
    dist = os.path.join(ROOT, "dist")
    manifest, files = build_manifest(dist)
    print(f"manifest: {len(manifest)} assets")

    session = api_json("POST", f"/accounts/{ACCOUNT_ID}/workers/scripts/{SCRIPT_NAME}/assets-upload-session", {"manifest": manifest})
    if not session.get("success"):
        raise RuntimeError(f"upload-session failed: {json.dumps(session)[:500]}")
    result = session["result"]
    session_jwt = result["jwt"]
    buckets = [b for b in result.get("buckets", []) if b]
    print(f"buckets to upload: {sum(len(b) for b in buckets)} files")

    completion_jwt = session_jwt
    for bucket in buckets:
        parts = []
        for h in bucket:
            rel, b64 = files[h]
            ctype = mimetypes.guess_type(rel)[0] or "application/null"
            parts.append((h, h, ctype, b64.encode()))
        res = api_multipart("/accounts/{}/workers/assets/upload?base64=true".format(ACCOUNT_ID), parts,
                            surrogate=False, extra_headers={"Authorization": f"Bearer {session_jwt}"})
        if not res.get("success"):
            raise RuntimeError(f"asset upload failed: {json.dumps(res)[:500]}")
        if res.get("result", {}).get("jwt"):
            completion_jwt = res["result"]["jwt"]
    print("assets uploaded")

    metadata = {
        "main_module": "worker.js",
        "compatibility_date": "2024-12-01",
        "compatibility_flags": [],
        "usage_model": "standard",
        "bindings": [{"name": "ASSETS", "type": "assets"}],
        "assets": {"jwt": completion_jwt, "config": {"run_worker_first": True}},
    }
    worker_js = open(os.path.join(ROOT, "cloudflare", "worker.js"), "rb").read()
    res = api_multipart(
        f"/accounts/{ACCOUNT_ID}/workers/scripts/{SCRIPT_NAME}",
        [
            ("metadata", None, "application/json", json.dumps(metadata).encode()),
            ("worker.js", "worker.js", "application/javascript+module", worker_js),
        ],
    )
    if not res.get("success"):
        raise RuntimeError(f"script upload failed: {json.dumps(res)[:800]}")
    print("deploy OK:", json.dumps(res.get("result", {}), ensure_ascii=False)[:300])


if __name__ == "__main__":
    main()
