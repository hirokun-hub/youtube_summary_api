"""Summarizer：保存済みの字幕と動画情報から、プロンプト v4 で要約を1回作る（設計書001 §5-5・§6-2）。

使用量から費用（ドル）と所要秒数を計算して返す。料金の定数と、見分けに使うコードの一覧はこの部品の中に置く。
"""

import json
import logging
import time
from pathlib import Path

import requests

from docs_worker.models import SummaryOutcome, parse_retry_after

logger = logging.getLogger(__name__)

MODEL = "gpt-6.1-terra"
REASONING_EFFORT = "high"
TEXT_VERBOSITY = "high"
SCHEMA_NAME = "youtube_summary_v4"
REQUEST_TIMEOUT = (10, 600)  # (接続, 読み取り) 秒。high の考える量では数分かかることがある

# 料金（100万トークンあたりのドル）
PRICE_INPUT_PER_M = 1.00
PRICE_CACHE_WRITE_PER_M = 1.25
PRICE_CACHE_READ_PER_M = 0.05
PRICE_OUTPUT_PER_M = 5.00

# 残高・利用上限切れ（OpenAI 公式「Error codes」2026-11-28 確認）
EXHAUSTED_ERROR_CODES = frozenset({
    "credit_balance_exhausted",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
})
EXHAUSTED_ERROR_TYPES = frozenset({"insufficient_quota"})

_PROMPTS_DIR = Path(__file__).parent / "prompts"
_LABEL_MANUAL = "作者が付けた字幕"
_LABEL_GENERATED = "自動生成の字幕"
_NONE = "（なし）"


def _load_prompts() -> tuple[str, str, dict]:
    instructions = (_PROMPTS_DIR / "summary_instructions_v4.md").read_text(encoding="utf-8").strip()
    template = (_PROMPTS_DIR / "summary_input_template_v4.md").read_text(encoding="utf-8").strip()
    schema = json.loads((_PROMPTS_DIR / "summary_schema_v4.json").read_text(encoding="utf-8"))
    return instructions, template, schema


INSTRUCTIONS, INPUT_TEMPLATE, OUTPUT_SCHEMA = _load_prompts()


def _text(value) -> str:
    return "" if value is None else str(value)


def build_input(caption: dict) -> str:
    """材料（B）を埋める。テンプレートの { } は単純な置き換えで埋める（材料の中の { } を壊さないため）。"""
    tags = caption.get("tags") or []
    is_generated = caption.get("is_generated")
    kind = _LABEL_GENERATED if is_generated else _LABEL_MANUAL
    replacements = {
        "{title}": _text(caption.get("title")),
        "{channel_name}": _text(caption.get("channel_name")),
        "{upload_date}": _text(caption.get("upload_date")),
        "{duration_string}": _text(caption.get("duration_string")),
        "{transcript_language}": _text(caption.get("transcript_language")),
        "{作者が付けた字幕 | 自動生成の字幕}": kind,
        "{tags}": "、".join(str(t) for t in tags) if tags else _NONE,
        "{description}": _text(caption.get("description")) or _NONE,
        "{transcript}": _text(caption.get("transcript")),
    }
    text = INPUT_TEMPLATE
    # 材料の値が後の置き換え対象を含んでも壊れないよう、一度に左から置き換える
    out, i = [], 0
    while i < len(text):
        for key, value in replacements.items():
            if text.startswith(key, i):
                out.append(value)
                i += len(key)
                break
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def build_request_body(caption: dict) -> dict:
    return {
        "model": MODEL,
        "instructions": INSTRUCTIONS,
        "input": build_input(caption),
        "reasoning": {"effort": REASONING_EFFORT},
        "text": {
            "verbosity": TEXT_VERBOSITY,
            "format": {"type": "json_schema", "name": SCHEMA_NAME, "strict": True, "schema": OUTPUT_SCHEMA},
        },
        # 作り置き無し（既定の implicit だと入力が 1.25倍の料金になるため）
        "prompt_cache_options": {"mode": "explicit"},
        "store": False,
    }


def usage_tokens(usage: dict) -> dict:
    """Responses API の usage を、費用の計算に使う4つのトークン数にそろえる。"""
    details = usage.get("input_tokens_details") or {}
    total_input = int(usage.get("input_tokens") or 0)
    cached = int(details.get("cached_tokens") or 0)
    cache_write = int(details.get("cache_write_tokens") or details.get("cache_creation_tokens") or 0)
    return {
        "input": max(0, total_input - cached - cache_write),
        "cached": cached,
        "cache_write": cache_write,
        "output": int(usage.get("output_tokens") or 0),
    }


def compute_cost_usd(tokens: dict) -> float:
    return (
        tokens.get("input", 0) * PRICE_INPUT_PER_M
        + tokens.get("cache_write", 0) * PRICE_CACHE_WRITE_PER_M
        + tokens.get("cached", 0) * PRICE_CACHE_READ_PER_M
        + tokens.get("output", 0) * PRICE_OUTPUT_PER_M
    ) / 1_000_000


def _retry_after(response: requests.Response) -> int | None:
    """秒数と HTTP 日時のどちらの形でも読む（RFC 9110 §10.2.3）。"""
    return parse_retry_after(response.headers.get("Retry-After"))


def _error_fields(response: requests.Response) -> tuple[str | None, str | None]:
    try:
        error = (response.json() or {}).get("error") or {}
    except ValueError:
        return None, None
    if not isinstance(error, dict):
        return None, None
    return error.get("code"), error.get("type")


def classify_error(response: requests.Response) -> SummaryOutcome:
    """HTTP の状態と error.code・error.type で「残高切れ／一時的／その他」を見分ける（§5-2）。"""
    status = response.status_code
    code, error_type = _error_fields(response)
    if status == 429 and (code in EXHAUSTED_ERROR_CODES or error_type in EXHAUSTED_ERROR_TYPES):
        return SummaryOutcome(kind=SummaryOutcome.EXHAUSTED, error_code=code or error_type)
    if status == 429 or status >= 500:
        return SummaryOutcome(kind=SummaryOutcome.TRANSIENT, retry_after=_retry_after(response),
                              error_code=f"OPENAI_{status}")
    return SummaryOutcome(kind=SummaryOutcome.FAILED, error_code=f"OPENAI_{status}")


def _output_text(data: dict) -> str | None:
    if isinstance(data.get("output_text"), str):
        return data["output_text"]
    for item in data.get("output") or []:
        if item.get("type") != "message":
            continue
        for content in item.get("content") or []:
            if content.get("type") == "output_text":
                return content.get("text")
    return None


def _parse_summary(text: str | None) -> dict | None:
    try:
        parsed = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    if not isinstance(parsed.get("summary_markdown"), str) or not parsed["summary_markdown"].strip():
        return None
    if not isinstance(parsed.get("overview"), str) or not isinstance(parsed.get("chapters"), list):
        return None
    chapters = [c for c in parsed["chapters"]
                if isinstance(c, dict) and isinstance(c.get("start"), str) and isinstance(c.get("label"), str)]
    return {"summary_markdown": parsed["summary_markdown"], "overview": parsed["overview"], "chapters": chapters}


class Summarizer:
    def __init__(self, api_key: str, base_url: str = "https://api.openai.com", session: requests.Session | None = None,
                 clock=time.monotonic):
        self._api_key = api_key
        self._url = base_url.rstrip("/") + "/v1/responses"
        self._session = session or requests.Session()
        self._clock = clock

    def __repr__(self) -> str:
        return "Summarizer(****)"

    def summarize(self, caption: dict) -> SummaryOutcome:
        body = build_request_body(caption)
        started = self._clock()
        try:
            response = self._session.post(
                self._url, json=body, timeout=REQUEST_TIMEOUT,
                headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
            )
        except requests.RequestException as exc:
            logger.warning("OpenAI へつながりませんでした: %s", type(exc).__name__)
            return SummaryOutcome(kind=SummaryOutcome.TRANSIENT, error_code="OPENAI_NETWORK")
        seconds = self._clock() - started

        if response.status_code != 200:
            outcome = classify_error(response)
            logger.warning("OpenAI の要約に失敗: status=%s 種類=%s", response.status_code, outcome.kind)
            return outcome
        try:
            data = response.json()
        except ValueError:
            return SummaryOutcome(kind=SummaryOutcome.FAILED, error_code="SUMMARY_INVALID_OUTPUT")

        tokens = usage_tokens(data.get("usage") or {})
        cost = compute_cost_usd(tokens)
        if data.get("status") not in (None, "completed"):
            return SummaryOutcome(kind=SummaryOutcome.FAILED, error_code="SUMMARY_INCOMPLETE",
                                  usage=tokens, cost_usd=cost, seconds=seconds)
        parsed = _parse_summary(_output_text(data))
        if parsed is None:
            return SummaryOutcome(kind=SummaryOutcome.FAILED, error_code="SUMMARY_INVALID_OUTPUT",
                                  usage=tokens, cost_usd=cost, seconds=seconds)
        return SummaryOutcome(kind=SummaryOutcome.OK, usage=tokens, cost_usd=cost, seconds=seconds, **parsed)
