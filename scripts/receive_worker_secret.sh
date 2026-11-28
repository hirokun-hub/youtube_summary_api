#!/usr/bin/env bash
# worker の秘密を1つ受け取り、確かめてから secrets フォルダのファイルを置き換える（WSL2 で動かす）。
#
# 標準入力に「値」「改行」「__END__」「改行」の順で渡す（送る側が最後まで送れたことの印）。
# 次のどれかなら、既存のファイルを1バイトも変えずに失敗で終わる（worker を作り直す前に止めるため）:
#   - 入力が空（送る側が値を出す前に失敗した）
#   - 最後の行が __END__ でない（途中で切れた）
#   - 値が空、または2行以上・空白を含む
# 値は画面にもログにも出さない。
#
# 使い方（Mac から。値は ai-vault が渡し、画面に出ない）:
#   ai-vault run --why "…" --env 'X=op://ai-vault/<項目ID>/<欄>' -- \
#     sh -c 'printf "%s\n__END__\n" "$X" | ssh wsl-sh "~/Development/youtube_summary_api/scripts/receive_worker_secret.sh <secrets名>"'
set -euo pipefail

name="${1:-}"
case "$name" in
  intake_api_key|caption_api_key|openai_api_key|google_oauth_client_id|google_oauth_client_secret|google_refresh_token) ;;
  *) echo "secrets名が正しくありません: ${name}" >&2; exit 2 ;;
esac

dir="${WORKER_SECRETS_DIR:-$HOME/.config/youtube-docs-worker/secrets}"
umask 077
mkdir -p "$dir"
chmod 700 "$dir"

received="$(mktemp "$dir/.${name}.recv.XXXXXX")"
value_file="$(mktemp "$dir/.${name}.value.XXXXXX")"
trap 'rm -f "$received" "$value_file"' EXIT

cat > "$received"

fail() { echo "$1（${name} は変えていません）" >&2; exit 1; }

[ -s "$received" ] || fail "何も届きませんでした"
[ "$(tail -n 1 "$received")" = "__END__" ] || fail "受信が途中で終わりました"
# 最後の __END__ の行を除いた残りが値。ちょうど1行で、空でなく、空白を含まないこと
sed '$d' "$received" > "$value_file"
[ "$(wc -l < "$value_file" | tr -d ' ')" = "1" ] || fail "値が1行ではありません"
value_len="$(tr -d '\n' < "$value_file" | wc -c | tr -d ' ')"
[ "$value_len" -gt 0 ] || fail "値が空です"
if tr -d '\n' < "$value_file" | grep -q '[[:space:]]'; then fail "値に空白が含まれています"; fi

# 改行を落として書き、同じフォルダの中で置き換える（置き換えは一瞬で、途中の状態が残らない）
tr -d '\n' < "$value_file" > "$received"
chmod 600 "$received"
mv -f "$received" "$dir/$name"
echo "${name} を置き換えました（${value_len} 文字）" >&2
