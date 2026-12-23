"""Runs one PC gall request through curl_cffi so Cloudflare sees a browser TLS fingerprint.

The Node worker speaks JSON on stdin/stdout: base64 bodies, manual redirects.
When the body exceeds the caller's limit, only `error: "too_large"` is returned.
"""
import base64
import ctypes
import json
import signal
import sys

from curl_cffi import CurlOpt, requests
from curl_cffi.requests.exceptions import Timeout


def die_with_parent():
    """Linux: SIGKILL the helper if the Node worker disappears mid-request."""
    try:
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)
    except Exception:
        pass


def main():
    request = json.load(sys.stdin)
    body = request.get("body")
    limit = request.get("limit")
    session = requests.Session(curl_options={CurlOpt.PROXY: request.get("proxy") or ""})
    try:
        try:
            response = session.request(
                (request.get("method") or "GET").upper(),
                request["url"],
                headers=request.get("headers") or {},
                cookies=request.get("cookies") or {},
                data=None if body is None else base64.b64decode(body),
                timeout=request.get("timeout", 20),
                allow_redirects=False,
                stream=True,
                impersonate="chrome124",
            )
        except Timeout as error:
            print(json.dumps({"error": "timeout", "message": str(error)}))
            sys.exit(1)
        headers = {}
        for name in ("content-type", "location"):
            value = response.headers.get(name)
            if value is not None:
                headers[name] = value
        output = {
            "status": response.status_code,
            "content_type": response.headers.get("content-type", ""),
            "headers": headers,
            "set_cookie": response.headers.get_list("set-cookie"),
        }
        length = response.headers.get("content-length")
        if limit is not None and length and length.isdigit() and int(length) > limit:
            output["error"] = "too_large"
        else:
            chunks = []
            size = 0
            try:
                for chunk in response.iter_content(chunk_size=16384):
                    size += len(chunk)
                    if limit is not None and size > limit:
                        output["error"] = "too_large"
                        break
                    chunks.append(chunk)
            except Timeout as error:
                print(json.dumps({"error": "timeout", "message": str(error)}))
                sys.exit(1)
            if "error" not in output:
                output["body"] = base64.b64encode(b"".join(chunks)).decode("ascii")
    finally:
        session.close()
    json.dump(output, sys.stdout)


if __name__ == "__main__":
    die_with_parent()
    main()
