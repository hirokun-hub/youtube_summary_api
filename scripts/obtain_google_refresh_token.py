"""Google の許可を取り直し、新しいリフレッシュトークンを標準出力にだけ出す（設計書001 step 8-7）。

一時停止の理由が「Google の許可切れ」になったときに、Mac で使う。標準ライブラリだけで動く。
  - 127.0.0.1 で受ける形（loopback）と PKCE（S256）を使う
  - 求める権限は drive.file だけ
  - リフレッシュトークンだけを標準出力に出し、それ以外の案内・エラーは標準エラーに出す

使い方（値を画面に出さないよう、標準出力はそのまま 1Password へ渡す）:
  ai-vault run --why "YouTube Docs WorkerのGoogle許可を取り直す" \
    --env 'GOOGLE_OAUTH_CLIENT_ID=op://ai-vault/mwrb25j7w3h4mygnmeuqpncwoa/client_id' \
    --env 'GOOGLE_OAUTH_CLIENT_SECRET=op://ai-vault/mwrb25j7w3h4mygnmeuqpncwoa/client_secret' \
    -- python3 scripts/obtain_google_refresh_token.py \
  | ai-vault edit --why "YouTube Docs WorkerのGoogle許可を更新" am7ede2bpnpyjghfxw6whtscfa --set-secret refresh_token
（項目名に「(」があり op:// の参照に名前を使えないため、項目の ID で書く。
  mwrb25j7… は「Google OAuth Client (youtube-docs-worker)」、am7ede2b… は「Google Refresh Token (youtube-docs-worker)」）
"""

import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/drive.file"
WAIT_SECONDS = 300


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


class _Receiver(http.server.BaseHTTPRequestHandler):
    """ブラウザから戻ってきた1回分の応答（code と state）を受け取る。"""
    result: dict = {}
    done = threading.Event()

    def do_GET(self):  # noqa: N802（http.server の決まった名前）
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if "code" not in query and "error" not in query:
            self.send_response(404)
            self.end_headers()
            return
        type(self).result = {k: v[0] for k, v in query.items()}
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("許可を受け取りました。このタブは閉じてかまいません。".encode("utf-8"))
        type(self).done.set()

    def log_message(self, format, *args):  # 受け取った URL（code を含む）をログに出さない
        return


def main() -> int:
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        _log("GOOGLE_OAUTH_CLIENT_ID と GOOGLE_OAUTH_CLIENT_SECRET を ai-vault run で渡してください")
        return 2

    server = http.server.HTTPServer(("127.0.0.1", 0), _Receiver)
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/"
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",  # 毎回リフレッシュトークンを出させる
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    })

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _log("ブラウザで Google の許可の画面を開きます。開かないときは次の URL を開いてください:")
    _log(url)
    webbrowser.open(url)
    received = _Receiver.done.wait(WAIT_SECONDS)
    server.shutdown()
    if not received:
        _log(f"{WAIT_SECONDS}秒待っても許可が届きませんでした")
        return 1

    result = _Receiver.result
    if result.get("error"):
        _log(f"許可されませんでした: {result['error']}")
        return 1
    if not secrets.compare_digest(result.get("state", ""), state):
        _log("state が一致しません（別の要求の応答の可能性）。やり直してください")
        return 1

    body = urllib.parse.urlencode({
        "code": result["code"],
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    }).encode("ascii")
    request = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            token = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            reason = json.loads(exc.read().decode("utf-8")).get("error")
        except (ValueError, AttributeError):
            reason = None
        _log(f"トークンの取得に失敗しました: HTTP {exc.code} {reason or ''}".rstrip())
        return 1
    except (urllib.error.URLError, TimeoutError) as exc:
        _log(f"トークンの取得で通信に失敗しました: {type(exc).__name__}")
        return 1

    refresh_token = token.get("refresh_token")
    if not refresh_token:
        _log("応答にリフレッシュトークンがありませんでした（許可の画面で同意し直してください）")
        return 1
    granted = set((token.get("scope") or "").split())
    if granted and granted != {SCOPE}:
        _log(f"注意：drive.file 以外の権限も含まれています: {sorted(granted - {SCOPE})}")
    sys.stdout.write(refresh_token)  # 改行を付けない（そのまま 1Password へ渡すため）
    sys.stdout.flush()
    _log("新しいリフレッシュトークンを標準出力へ渡しました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
