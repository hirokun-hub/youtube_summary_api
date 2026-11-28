"""設計書001 step 4-2: Summarizer（通信はモック）。"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from docs_worker import summarizer as sm
from docs_worker.models import SummaryOutcome

ROOT = Path(__file__).resolve().parents[2]

CAPTION = {
    "title": "テスト動画",
    "channel_name": "テストch",
    "upload_date": "2026-11-20",
    "duration_string": "10:05",
    "transcript_language": "ja",
    "is_generated": True,
    "tags": ["AI", "要約"],
    "description": "概要 {title} です",
    "transcript": "[00:00:01] こんにちは\n[00:00:05] 本題です",
}


def _resp(status=200, payload=None, headers=None):
    r = MagicMock(spec=requests.Response)
    r.status_code = status
    r.headers = headers or {}
    r.json.return_value = payload if payload is not None else {}
    return r


def _ok_payload(text=None, usage=None):
    text = text if text is not None else json.dumps(
        {"summary_markdown": "## 結論\n本文", "overview": "概要です", "chapters": [{"start": "00:01", "label": "あいさつ"}]},
        ensure_ascii=False)
    return {
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "content": [{"type": "output_text", "text": text}]},
        ],
        "usage": usage or {"input_tokens": 9000, "input_tokens_details": {"cached_tokens": 1000},
                           "output_tokens": 2000, "output_tokens_details": {"reasoning_tokens": 800}},
    }


def _summarizer(response=None, side_effect=None, clock_values=(100.0, 131.5)):
    session = MagicMock()
    if side_effect is not None:
        session.post.side_effect = side_effect
    else:
        session.post.return_value = response
    ticks = iter(clock_values)
    return sm.Summarizer("sk-test-SECRET", base_url="http://stub/", session=session, clock=lambda: next(ticks)), session


# --- プロンプト（4-1） ---

def test_sm_prompts_are_copied_unchanged():
    """docs_worker/prompts/ の中身は v4 の A・B・C と同じ。"""
    import re
    doc = (ROOT / "docs/summary-eval/2026-11-28_prompt_v4.md").read_text(encoding="utf-8")
    blocks = [b for _, b in re.findall(r"```(\w+)\n(.*?)\n```", doc, re.S)][:3]
    assert sm.INSTRUCTIONS == blocks[0].strip()
    assert sm.INPUT_TEMPLATE == blocks[1].strip()
    assert sm.OUTPUT_SCHEMA == json.loads(blocks[2])


# --- 材料（B）の埋め方 ---

def test_sm_input_generated_label_and_tags():
    text = sm.build_input(CAPTION)
    assert "字幕：ja（自動生成の字幕）" in text
    assert "タグ：AI、要約" in text
    assert "投稿日：2026-11-20" in text
    assert "長さ：10:05" in text
    assert "タイトル：テスト動画" in text
    assert "概要 {title} です" in text  # 材料の中の { } を壊さない
    assert "[00:00:05] 本題です" in text
    assert "{" not in text.replace("{title}", "")


def test_sm_input_manual_label_and_no_tags():
    text = sm.build_input({**CAPTION, "is_generated": False, "tags": [], "description": None})
    assert "字幕：ja（作者が付けた字幕）" in text
    assert "タグ：（なし）" in text


# --- 要求の本文 ---

def test_sm_request_body():
    result, session = _summarizer(_resp(200, _ok_payload()))
    result.summarize(CAPTION)
    url = session.post.call_args.args[0]
    kwargs = session.post.call_args.kwargs
    body = kwargs["json"]
    assert url == "http://stub/v1/responses"
    assert body["model"] == "gpt-6.1-terra"
    assert body["reasoning"] == {"effort": "high"}
    assert body["text"]["verbosity"] == "high"
    assert body["text"]["format"]["type"] == "json_schema"
    assert body["text"]["format"]["strict"] is True
    assert body["text"]["format"]["schema"] == sm.OUTPUT_SCHEMA
    assert body["prompt_cache_options"] == {"mode": "explicit"}
    assert body["instructions"] == sm.INSTRUCTIONS
    assert kwargs["headers"]["Authorization"] == "Bearer sk-test-SECRET"


def test_sm_success_outcome_and_seconds():
    result, _ = _summarizer(_resp(200, _ok_payload()))
    outcome = result.summarize(CAPTION)
    assert outcome.kind == SummaryOutcome.OK
    assert outcome.summary_markdown.startswith("## 結論")
    assert outcome.chapters == [{"start": "00:01", "label": "あいさつ"}]
    assert outcome.seconds == pytest.approx(31.5)
    assert outcome.usage == {"input": 8000, "cached": 1000, "cache_write": 0, "output": 2000}


# --- 費用の計算 ---

def test_sm_cost_calculation():
    tokens = {"input": 1_000_000, "cache_write": 1_000_000, "cached": 1_000_000, "output": 1_000_000}
    assert sm.compute_cost_usd(tokens) == pytest.approx(1.00 + 1.25 + 0.05 + 5.00)
    usage = {"input_tokens": 90279, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
             "output_tokens": 11430}
    # 試験 H の実測（90,279 入力・11,430 出力）でおよそ $0.147
    assert sm.compute_cost_usd(sm.usage_tokens(usage)) == pytest.approx(0.14743, abs=1e-5)


def test_sm_cache_write_tokens_priced_separately():
    usage = {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 200, "cache_write_tokens": 300},
             "output_tokens": 0}
    tokens = sm.usage_tokens(usage)
    assert tokens == {"input": 500, "cached": 200, "cache_write": 300, "output": 0}


# --- 見分け ---

@pytest.mark.parametrize("code", sorted(sm.EXHAUSTED_ERROR_CODES))
def test_sm_exhausted_codes(code):
    result, _ = _summarizer(_resp(429, {"error": {"code": code, "type": "x", "message": "m"}}), clock_values=(0, 1))
    assert result.summarize(CAPTION).kind == SummaryOutcome.EXHAUSTED


def test_sm_insufficient_quota_type_is_exhausted():
    result, _ = _summarizer(_resp(429, {"error": {"code": None, "type": "insufficient_quota"}}), clock_values=(0, 1))
    assert result.summarize(CAPTION).kind == SummaryOutcome.EXHAUSTED


@pytest.mark.parametrize("status,headers,retry_after", [
    (429, {"Retry-After": "12"}, 12),
    (429, {}, None),
    (500, {}, None),
    (503, {"Retry-After": "30"}, 30),
])
def test_sm_transient(status, headers, retry_after):
    payload = {"error": {"code": "rate_limit_exceeded", "type": "requests"}} if status == 429 else {}
    result, _ = _summarizer(_resp(status, payload, headers), clock_values=(0, 1))
    outcome = result.summarize(CAPTION)
    assert outcome.kind == SummaryOutcome.TRANSIENT and outcome.retry_after == retry_after


def test_sm_network_error_is_transient():
    result, _ = _summarizer(side_effect=requests.ConnectionError("boom"), clock_values=(0, 1))
    assert result.summarize(CAPTION).kind == SummaryOutcome.TRANSIENT


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_sm_other_errors_are_failed(status):
    result, _ = _summarizer(_resp(status, {"error": {"code": "invalid_request_error"}}), clock_values=(0, 1))
    assert result.summarize(CAPTION).kind == SummaryOutcome.FAILED


@pytest.mark.parametrize("text", ["not json", "[]", json.dumps({"summary_markdown": "", "overview": "", "chapters": []})])
def test_sm_invalid_output_is_failed(text):
    result, _ = _summarizer(_resp(200, _ok_payload(text=text)))
    outcome = result.summarize(CAPTION)
    assert outcome.kind == SummaryOutcome.FAILED and outcome.error_code == "SUMMARY_INVALID_OUTPUT"


def test_sm_repr_hides_key():
    result, _ = _summarizer(_resp(200, _ok_payload()))
    assert "SECRET" not in repr(result)
