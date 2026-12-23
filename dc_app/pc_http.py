"""Runs one PC gall request through curl_cffi so Cloudflare sees a browser TLS fingerprint.

The Node worker speaks JSON on stdin/stdout: base64 bodies, manual redirects.
"""
import base64
import json
import sys

from curl_cffi import CurlOpt, requests
from curl_cffi.requests.exceptions import Timeout


def main():
    request = json.load(sys.stdin)
    body = request.get("body")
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
            "body": base64.b64encode(response.content or b"").decode("ascii"),
        }
    finally:
        session.close()
    json.dump(output, sys.stdout)


if __name__ == "__main__":
    main()
