"""E2E-06 の残高切れ試験用のスタブ（設計書001 step 8・E2E-06）。字幕 API・OpenAI・Google の代わりを1つで行う。

本番から切り離した専用の Compose プロジェクト（compose.worker-e2e.yml）の中だけで動かす。標準ライブラリだけで動く。

  POST /caption/api/v1/summary            字幕 API の代わり（いつも字幕つきで成功）
  POST /openai/v1/responses               OpenAI Responses API の代わり（mode で 429 の残高切れ／成功を切り替える）
  POST /google/token                      Google のトークンの代わり
  POST /google/upload/files               Drive の作成（multipart）の代わり。appProperties を覚える
  GET  /google/drive/files                Drive の検索の代わり（覚えた job_id で探す）
  GET  /google/docs/documents/{id}        Docs の読み取りの代わり
  POST /google/docs/documents/{id}:batchUpdate  Docs の更新の代わり
  POST /control/mode  {"openai": "exhausted" | "ok"}   試験から振る舞いを切り替える
  GET  /control/state                     呼ばれた回数と、返した残高切れのコードの記録
"""

import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# OpenAI 公式「Error codes」の残高・利用上限切れのコード（設計書 §5-2）。順に返す
EXHAUSTED_CODES = (
    "credit_balance_exhausted",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
)

SUMMARY_JSON = {
    "summary_markdown": "## 結論\n\nスタブの要約です。\n\n## 要点\n\n- 1つ目の要点\n- 2つ目の要点",
    "overview": "スタブの概要です。",
    "chapters": [{"start": "00:00", "label": "はじめに"}, {"start": "00:30", "label": "まとめ"}],
}

_lock = threading.Lock()
_state = {
    "openai_mode": "exhausted",
    "openai_calls": 0,
    "exhausted_codes_sent": [],
    "caption_calls": 0,
    "created": {},  # document_id -> {"name", "job_id", "video_id", "created_time"}
}


def _caption_payload(url: str) -> dict:
    match = re.search(r"v=([A-Za-z0-9_-]{11})", url or "")
    video_id = match.group(1) if match else "unknownvid0"
    return {
        "success": True,
        "status": "ok",
        "message": "ok",
        "title": f"E2E-06 スタブの動画 {video_id}",
        "channel_name": "スタブのチャンネル",
        "channel_id": "UCstubstubstubstubstub00",
        "upload_date": "2026-11-29",
        "duration": 60,
        "duration_string": "1:00",
        "view_count": 1,
        "like_count": 0,
        "thumbnail_url": None,
        "description": "スタブの概要欄",
        "tags": ["スタブ"],
        "categories": ["Education"],
        "transcript": "これはスタブの字幕です。試験のための文字起こしです。",
        "transcript_language": "ja",
        "is_generated": True,
        "error_code": None,
        "quota": {"consumed_units_today": 1, "daily_limit": 10000, "remaining_units_estimate": 9999},
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        print("[stub] " + (format % args), flush=True)

    def _json(self, status: int, body: dict, headers: dict | None = None) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/control/state":
            with _lock:
                return self._json(200, {k: v for k, v in _state.items()})
        if path == "/google/drive/files":
            query = parse_qs(parsed.query).get("q", [""])[0]
            match = re.search(r"value='([0-9a-f-]{36})'", query)
            job_id = match.group(1) if match else None
            with _lock:
                files = [{"id": doc_id, "createdTime": info["created_time"]}
                         for doc_id, info in _state["created"].items() if info["job_id"] == job_id]
            return self._json(200, {"files": files, "incompleteSearch": False})
        if path.startswith("/google/docs/documents/"):
            return self._json(200, {"revisionId": "stub-rev-1", "inlineObjects": {}})
        return self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        raw = self._body()
        if path == "/control/mode":
            body = json.loads(raw or b"{}")
            with _lock:
                if body.get("openai") in ("exhausted", "ok"):
                    _state["openai_mode"] = body["openai"]
                return self._json(200, {"openai_mode": _state["openai_mode"]})
        if path == "/caption/api/v1/summary":
            with _lock:
                _state["caption_calls"] += 1
            url = (json.loads(raw or b"{}") or {}).get("url", "")
            return self._json(200, _caption_payload(url))
        if path == "/openai/v1/responses":
            with _lock:
                _state["openai_calls"] += 1
                mode = _state["openai_mode"]
                if mode == "exhausted":
                    code = EXHAUSTED_CODES[len(_state["exhausted_codes_sent"]) % len(EXHAUSTED_CODES)]
                    _state["exhausted_codes_sent"].append(code)
            if mode == "exhausted":
                # 残高・利用上限切れは使用量を返さない（費用はかからない）
                return self._json(429, {"error": {"message": "stub: quota exhausted", "type": "invalid_request_error",
                                                  "param": None, "code": code}})
            return self._json(200, {
                "id": f"resp_stub_{uuid.uuid4().hex[:8]}",
                "status": "completed",
                "output": [{"type": "message", "content": [
                    {"type": "output_text", "text": json.dumps(SUMMARY_JSON, ensure_ascii=False)}]}],
                "usage": {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 0},
                          "output_tokens": 500},
            })
        if path == "/google/token":
            return self._json(200, {"access_token": "stub-access-token", "expires_in": 3600, "token_type": "Bearer"})
        if path == "/google/upload/files":
            text = raw.decode("utf-8", errors="replace")
            # multipart の1つ目の部分（メタデータの JSON）だけを読む
            first_part = text.split("\r\n\r\n", 1)[-1].split("\r\n--", 1)[0]
            try:
                meta = json.loads(first_part)
            except ValueError:
                meta = {}
            props = meta.get("appProperties") or {}
            doc_id = f"stubdoc{uuid.uuid4().hex[:16]}"
            with _lock:
                _state["created"][doc_id] = {"name": meta.get("name"), "job_id": props.get("job_id"),
                                             "video_id": props.get("video_id"),
                                             "created_time": "2026-11-29T00:00:00.000Z"}
            return self._json(200, {"id": doc_id})
        if path.startswith("/google/docs/documents/") and path.endswith(":batchUpdate"):
            return self._json(200, {"replies": []})
        return self._json(404, {"error": "not found"})


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", 9000), Handler)
    print("[stub] 0.0.0.0:9000 で待ち受けます", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
