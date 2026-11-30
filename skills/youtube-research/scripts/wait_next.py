#!/usr/bin/env python3
"""見張り役。送った動画のうち、まだ知らせていないものが1本以上終わったら、それを出して終わる。鍵は要らない。

使い方: python3 wait_next.py --state FILE
  長く待つので、裏で走らせて終わりを待つ（Claude Code は run_in_background、Codex は実行したセルを wait で待つ）。
  終わったら出力を読んで解説し、まだ残っていればもう一度走らせる。

出力（JSON）と終了コード:
  0: settled に新しく終わった動画（completed か failed）。remaining が 0 なら全部終わり
  3: stalled。決めた時間（既定10分）状態が1つも動かなかった。status_page をユーザーに伝える
  1: ワーカーにつながらない状態が続いた
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from _common import WORKER_URL, ApiError, http_json, print_json

SETTLED = ("completed", "failed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True)
    ap.add_argument("--poll", type=float, default=20.0, help="状態を聞く間隔（秒）")
    ap.add_argument("--stall-minutes", type=float, default=10.0, help="何分動かなければ止まったとみなすか")
    args = ap.parse_args()

    with open(args.state, encoding="utf-8") as f:
        state = json.load(f)
    ids = [j["job_id"] for j in state["jobs"]]
    reported = set(state.get("reported", []))
    if all(i in reported for i in ids):  # もう全部知らせ終わっている（待ち続けない）
        print_json({"settled": [], "remaining": 0, "all_done": True, "progress": f"{len(reported)}/{len(ids)}"})
        return 0

    last_sig, last_change, net_fail_since = None, time.monotonic(), None
    while True:
        try:
            res = http_json("GET", f"{WORKER_URL}/api/v1/jobs?ids={','.join(ids)}", timeout=30)
            net_fail_since = None
        except (ApiError, OSError) as e:
            net_fail_since = net_fail_since or time.monotonic()
            if time.monotonic() - net_fail_since > args.stall_minutes * 60:
                print_json({"error": f"ワーカーにつながりません: {e}", "status_page": f"{WORKER_URL}/"})
                return 1
            time.sleep(args.poll)
            continue

        jobs = {j["job_id"]: j for j in res.get("jobs", [])}
        # 見つからない受付番号は「終わった（失敗）」として一度だけ知らせる（待ち続けないため）
        for missing in res.get("not_found", []):
            jobs[missing] = {"job_id": missing, "status": "failed", "last_error": "not_found"}
        sig = tuple(sorted((k, v.get("status"), json.dumps(v.get("failures"), sort_keys=True)) for k, v in jobs.items()))
        if sig != last_sig:
            last_sig, last_change = sig, time.monotonic()

        fresh = [j for k, j in jobs.items() if j.get("status") in SETTLED and k not in reported]
        if fresh:
            reported.update(j["job_id"] for j in fresh)
            state["reported"] = sorted(reported)
            with open(args.state, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=1)
            remaining = sum(1 for k in ids if k not in reported)
            print_json({"settled": fresh, "remaining": remaining, "all_done": remaining == 0,
                        "progress": f"{len(reported)}/{len(ids)}"})
            return 0

        if time.monotonic() - last_change > args.stall_minutes * 60:
            waiting = {k: jobs[k].get("status") for k in ids if k not in reported and k in jobs}
            print_json({"stalled": True, "minutes": args.stall_minutes, "waiting": waiting,
                        "status_page": f"{WORKER_URL}/"})
            return 3
        time.sleep(args.poll)


if __name__ == "__main__":
    sys.exit(main())
