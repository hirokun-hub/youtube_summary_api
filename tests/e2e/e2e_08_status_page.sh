#!/usr/bin/env bash
# E2E-08：状態ページ（設計書001 変わること 8）
#
# 実行環境：デプロイ後。Mac（Tailscale の中）から、Playwright CLI で状態ページを鍵なしで開き、snapshot の中身を調べる。
# ブラウザは shared-browser の手順（connect → tab-new → … → tab-close → leave）で開いて閉じる。お金はかからない。
#   bash tests/e2e/e2e_08_status_page.sh
# 一時停止の理由の表示は E2E-06 の専用環境で確かめる（本番を一時停止させないため）。ここでは「動作中」を確かめる。
set -euo pipefail

URL="${WORKER_BASE_URL:-https://endoke-pc.tailee48cd.ts.net:8445}/"
SB=/Users/hironomac2025/.agents/skills/shared-browser/scripts/shared_browser.py
REPO_ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
OUT="$(mktemp -d)"

python3 "$SB" check-config --fix
connect_out="$(python3 "$SB" connect)"
ME="$(printf '%s\n' "$connect_out" | sed -n 's/^つないだ: \(sb-[A-Za-z0-9-]*\).*/\1/p' | head -1)"
[ -n "$ME" ] || { echo "接続口の名前が読めませんでした" >&2; exit 1; }

cleanup() {
  (cd "$REPO_ROOT" && playwright-cli -s="$ME" tab-close) || true
  python3 "$SB" leave --me "$ME" || true
}
trap cleanup EXIT

cd "$REPO_ROOT"
playwright-cli -s="$ME" tab-new "$URL" >/dev/null
playwright-cli -s="$ME" snapshot > "$OUT/snapshot.txt"

fail=0
for expected in "YouTube要約ワーカー" "動作中" "待ち" "やり直し待ち" "費用（今日）" "費用（全期間）" \
                "処理中" "最近の完了" "失敗で確定" "60秒ごとに自動で読み直します"; do
  if grep -q -- "$expected" "$OUT/snapshot.txt"; then
    echo "ある: $expected"
  else
    echo "無い: $expected" >&2; fail=1
  fi
done
# 最近の完了に、ドキュメントへのリンクがある
if grep -q "docs.google.com/document/d/" "$OUT/snapshot.txt"; then echo "ある: ドキュメントへのリンク"; else echo "無い: ドキュメントへのリンク" >&2; fail=1; fi
# 鍵なしで開けた（鍵を求める文言・401 が無い）
if grep -q "鍵がないか、違います" "$OUT/snapshot.txt"; then echo "鍵を求められました" >&2; fail=1; fi

# スマホの幅で横にずれない
node ~/.claude/skills/mobile-check/check.mjs "$URL" --strict || fail=1

[ "$fail" -eq 0 ] && echo "E2E-08 合格" || { echo "E2E-08 不合格" >&2; exit 1; }
