#!/usr/bin/env python3
"""YouTube を2〜5回検索し、重複を除いて、提案を考えるのに要る項目だけを短く出す。

使い方（鍵は ai-vault run が渡す）:
  ai-vault run --why "YouTube Summary API Key で YouTube を検索する" \
    --env 'YT_SUMMARY_API_KEY=op://ai-vault/dx7p4ic2wiqy5zxndebyy2d3hq/credential' \
    -- python3 search.py --plan '[{"q":"AI news","relevance_language":"en","published_after":"2026-11-23T00:00:00Z"},
                                  {"q":"AI 最新 ニュース 海外"}]'

--plan の各要素: q（必須）・order（relevance/date/rating/viewCount）・published_after・published_before
（RFC 3339・時差つき）・video_duration（any/short/medium/long）・region_code・relevance_language・channel_id

守ること（ここで機械的に止める）:
- 検索は2〜5回（ユーザーの決定）。6回以上は1回の実行で受け付けない
- 1日の利用枠の残りが 30% を切ったら、残りの検索をやめて知らせる（枠は文字起こしと共有のため）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time

from _common import SEARCH_API_URL, ApiError, http_json, man, require_env

MIN_QUERIES = 2
MAX_QUERIES = 5
QUOTA_FLOOR_RATIO = 0.30
PLAN_KEYS = {"q", "order", "published_after", "published_before", "video_duration", "region_code",
             "relevance_language", "channel_id"}


def run_query(key: str, item: dict) -> dict:
    """1回検索する。手元のレート制限（429 CLIENT_RATE_LIMITED）だけは1回待って打ち直す。"""
    for attempt in range(2):
        try:
            return http_json("POST", f"{SEARCH_API_URL}/api/v1/search", headers={"X-API-KEY": key}, body=item)
        except ApiError as e:
            code = (e.body or {}).get("error_code")
            if e.status == 429 and code == "CLIENT_RATE_LIMITED" and attempt == 0:
                time.sleep(min(int((e.body or {}).get("retry_after") or 10), 60))
                continue
            raise
    raise AssertionError("unreachable")


def slim(v: dict) -> dict:
    views, avg = v.get("view_count"), v.get("channel_avg_views")
    marks = []
    if v.get("has_paid_product_placement"):
        marks.append("有料宣伝あり")
    if v.get("contains_synthetic_media"):
        marks.append("AI生成の申告")
    if v.get("made_for_kids"):
        marks.append("子供向け")
    desc = re.sub(r"\s+", " ", v.get("description") or "").strip()
    return {
        "video_id": v["video_id"],
        "url": f"https://www.youtube.com/watch?v={v['video_id']}",
        "title": v.get("title"),
        "channel": v.get("channel_name"),
        "minutes": round((v.get("duration") or 0) / 60),
        "date": v.get("upload_date"),
        "views": views,
        "vs_channel_avg": round(views / avg, 1) if views and avg else None,
        "like_pct": round((v.get("like_view_ratio") or 0) * 100, 1),
        "subscribers": v.get("channel_follower_count"),
        "marks": marks,
        "desc": desc[:140] + ("…" if len(desc) > 140 else ""),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", required=True, help="検索の並び（JSON の配列）")
    ap.add_argument("--per-query", type=int, default=30, help="1回の検索から残す上位の本数（既定30）")
    ap.add_argument("--json", action="store_true", help="短い行ではなく JSON で出す")
    args = ap.parse_args()

    try:
        plan = json.loads(args.plan)
    except json.JSONDecodeError as e:
        print(f"--plan を JSON として読めません: {e}", file=sys.stderr)
        return 2
    if not isinstance(plan, list) or not all(isinstance(p, dict) and p.get("q") for p in plan):
        print("--plan は q を持つ要素の配列にしてください", file=sys.stderr)
        return 2
    if not MIN_QUERIES <= len(plan) <= MAX_QUERIES:
        print(f"検索は {MIN_QUERIES}〜{MAX_QUERIES} 回にしてください（いま {len(plan)} 回）。"
              f"{MAX_QUERIES} 回を超えて探すときは、ユーザーに確かめてから別に実行します", file=sys.stderr)
        return 2
    for p in plan:
        extra = set(p) - PLAN_KEYS
        if extra:
            print(f"--plan に使えない項目があります: {sorted(extra)}", file=sys.stderr)
            return 2

    key = require_env("YT_SUMMARY_API_KEY")
    videos: dict[str, dict] = {}
    queries = []
    quota = None
    stopped = None
    for i, item in enumerate(plan, 1):
        if quota and quota.get("daily_limit"):
            remain = quota.get("remaining_units_estimate") or 0
            if remain < quota["daily_limit"] * QUOTA_FLOOR_RATIO:
                stopped = f"利用枠の残りが {remain} で 30% を切ったため、{i} 回目以降の検索をやめました（枠は文字起こしと共有）"
                break
        try:
            res = run_query(key, item)
        except ApiError as e:
            code = (e.body or {}).get("error_code")
            queries.append({"n": i, "q": item["q"], "error": f"HTTP {e.status} {code or ''}".strip()})
            if code == "QUOTA_EXCEEDED":
                stopped = "YouTube の1日の利用枠を使い切りました。日本時間 17:00（太平洋時間 0:00）以降に戻ります"
                break
            continue
        except OSError as e:  # つながらない（Tailscale が切れている・Windows が止まっている など）
            queries.append({"n": i, "q": item["q"], "error": f"つながりません: {e}"})
            continue
        quota = res.get("quota") or quota
        results = (res.get("results") or [])[: args.per_query]
        queries.append({"n": i, "q": item["q"], "count": len(results)})
        for rank, v in enumerate(results, 1):
            s = videos.get(v["video_id"])
            if s is None:
                s = slim(v)
                s["hits"] = []
                videos[v["video_id"]] = s
            s["hits"].append(f"{i}-{rank}")

    out = {"queries": queries, "stopped": stopped, "videos": list(videos.values()),
           "quota": {k: (quota or {}).get(k) for k in ("consumed_units_today", "remaining_units_estimate",
                                                         "daily_limit", "reset_at_jst")}}
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
        return 0 if videos else 1

    q = out["quota"]
    print(f"# 検索 {len(queries)}回・重複を除いて {len(videos)}本"
          f"・利用枠 本日 {q['consumed_units_today']} / 残り {q['remaining_units_estimate']}")
    for x in queries:
        print(f"- 検索{x['n']}「{x['q']}」: " + (x.get("error") or f"{x['count']}本"))
    if stopped:
        print(f"- 止めた理由: {stopped}")
    print("# 動画（hits=検索番号-順位）")
    for v in videos.values():
        ratio = f"×{v['vs_channel_avg']}" if v["vs_channel_avg"] is not None else "×?"
        marks = f" [{'・'.join(v['marks'])}]" if v["marks"] else ""
        print(f"{v['video_id']} | {v['minutes']}分 | {v['date']} | {man(v['views'])}回 {ratio} | "
              f"高評価{v['like_pct']}% | 登録{man(v['subscribers'])} | {v['channel']} | {v['title']}{marks} | "
              f"hits={','.join(v['hits'])} | {v['desc']}")
    return 0 if videos else 1


if __name__ == "__main__":
    sys.exit(main())
