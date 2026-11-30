#!/usr/bin/env python3
"""ユーザーが OK を出した動画を、文書化ワーカーへまとめて送り、見張り役が使う記録ファイルを作る。

使い方（鍵は ai-vault run が渡す）:
  ai-vault run --why "YouTube Docs Worker Intake Key で文書化ワーカーへ動画を送る" \
    --env 'YT_INTAKE_KEY=op://ai-vault/qr425gofym75gyljsptkupukzy/credential' \
    -- python3 submit.py --state "$TMPDIR/youtube-research-20261130-1600.json" VIDEO_ID_or_URL ...

送ると要約の費用がかかり、取り消せない。ユーザーの OK を受けてから実行する（SKILL.md）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

from _common import WORKER_URL, ApiError, http_json, print_json, require_env

VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def to_url(x: str) -> str:
    return f"https://www.youtube.com/watch?v={x}" if VIDEO_ID.match(x) else x


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True, help="見張り役と分け合う記録ファイル（新しく作る）")
    ap.add_argument("videos", nargs="+", help="動画ID か YouTube の URL")
    args = ap.parse_args()
    if os.path.exists(args.state):
        print(f"記録ファイルがもうあります: {args.state}（送り直しを防ぐため、別の名前にしてください）", file=sys.stderr)
        return 2

    key = require_env("YT_INTAKE_KEY")
    urls = list(dict.fromkeys(to_url(v) for v in args.videos))
    try:
        res = http_json("POST", f"{WORKER_URL}/api/v1/jobs", headers={"X-API-KEY": key}, body={"urls": urls})
    except ApiError as e:
        print_json({"ok": False, "status": e.status, "detail": (e.body or {}).get("detail"),
                    "rejected": (e.body or {}).get("rejected")})
        return 1
    except OSError as e:
        print_json({"ok": False, "error": f"ワーカーにつながりません: {e}"})
        return 1

    jobs = [{"job_id": j["job_id"], "video_id": j["video_id"], "merged": j.get("merged", False)}
            for j in res.get("jobs", [])]
    os.makedirs(os.path.dirname(os.path.abspath(args.state)), exist_ok=True)
    with open(args.state, "w", encoding="utf-8") as f:
        json.dump({"created": datetime.now(timezone.utc).isoformat(), "worker": WORKER_URL,
                   "jobs": jobs, "reported": []}, f, ensure_ascii=False, indent=1)
    print_json({"ok": True, "message": res.get("message"), "accepted": res.get("accepted_count"),
                "merged": res.get("merged_count"), "queued_now": res.get("queued_count"),
                "rejected": res.get("rejected"), "jobs": jobs, "state": args.state})
    return 0


if __name__ == "__main__":
    sys.exit(main())
