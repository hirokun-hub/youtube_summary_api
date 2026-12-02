"""WorkerSettings：起動に要る値を1か所で読み、足りなければ起動を止める（設計書001 §6-2）。

秘密はファイル（/run/secrets/…）から読み、環境変数では受け取らない（docker inspect で見えるため）。
秘密の値は repr・ログ・例外文に出さない。
"""

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

SECRET_NAMES = (
    "intake_api_key",
    "caption_api_key",
    "openai_api_key",
    "google_oauth_client_id",
    "google_oauth_client_secret",
    "google_refresh_token",
)

DEFAULT_SECRETS_DIR = "/run/secrets"
DEFAULT_CAPTION_API_URL = "http://api:10000/api/v1/summary"
DEFAULT_DRIVE_FOLDER_ID = "1YLBhK4IjfjxiNkC1lTuwufOV5xN7PjQt"  # フォルダ「YouTube文字起こし」
DEFAULT_DB_PATH = "/app/data/worker/worker.db"
DEFAULT_JPY_PER_USD = 155.0
DEFAULT_OPENAI_API_BASE_URL = "https://api.openai.com"
DEFAULT_GOOGLE_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_GOOGLE_DRIVE_API_BASE_URL = "https://www.googleapis.com/drive/v3"
DEFAULT_GOOGLE_DRIVE_UPLOAD_BASE_URL = "https://www.googleapis.com/upload/drive/v3"
DEFAULT_GOOGLE_DOCS_API_BASE_URL = "https://docs.googleapis.com/v1"
DEFAULT_PAUSE_PROBE_INTERVAL_SECONDS = 1800.0
DEFAULT_PACER_INTERVAL_SECONDS = 60.0
MIN_INTAKE_KEY_LENGTH = 32
# 状態ページの自動更新（設計書001-2 §6-2）。CSP にそのまま書くので、http(s)://ホスト(:ポート) の形だけを受け付ける
# （パス・クエリ・空白・* ・' ・; などの余計な指示を混ぜさせない）。ホストとポートも、ブラウザが使える値だけにする
_STATUS_PAGE_ORIGIN_RE = re.compile(r"https?://(?P<host>[A-Za-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?")
_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


class SettingsError(RuntimeError):
    """起動に要る値が足りない。メッセージには名前だけを入れ、値は入れない。"""


@dataclass(frozen=True)
class Secrets:
    """秘密の値。repr に値を出さない。"""
    intake_api_key: str = field(repr=False)
    caption_api_key: str = field(repr=False)
    openai_api_key: str = field(repr=False)
    google_oauth_client_id: str = field(repr=False)
    google_oauth_client_secret: str = field(repr=False)
    google_refresh_token: str = field(repr=False)

    def __repr__(self) -> str:
        return "Secrets(****)"

    __str__ = __repr__


@dataclass(frozen=True)
class WorkerSettings:
    secrets: Secrets
    caption_api_url: str
    drive_folder_id: str
    jpy_per_usd: float
    db_path: str
    openai_api_base_url: str
    google_oauth_token_url: str
    google_drive_api_base_url: str
    google_drive_upload_base_url: str
    google_docs_api_base_url: str
    pause_probe_interval_seconds: float
    pacer_interval_seconds: float
    status_page_origin: str = ""  # 空なら自動更新なし（今までどおり60秒ごとの読み直し）


def _read_secret(directory: Path, name: str) -> str:
    path = directory / name
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise SettingsError(f"秘密のファイルがありません: {name}") from None
    except PermissionError:
        raise SettingsError(f"秘密のファイルを読めません（権限）: {name}") from None
    except UnicodeDecodeError:
        raise SettingsError(f"秘密のファイルの文字の形が正しくありません: {name}") from None
    if not value:
        raise SettingsError(f"秘密のファイルが空です: {name}")
    return value


def _float_env(env: dict, name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        raise SettingsError(f"設定の値が数ではありません: {name}") from None
    if value <= 0:
        raise SettingsError(f"設定の値は正の数にしてください: {name}")
    return value


def _valid_origin_host(host: str) -> bool:
    """IPv4 の4つ組、またはドメイン名（空の部分・先頭や末尾のハイフン・長すぎる部分や全体は不可）。
    最後の部分が数字だけのものは IPv4 として読まれるので、IPv4 として正しいものだけを認める（256.256.256.256 や 1.2.3 は不可）。"""
    labels = host.split(".")
    if len(host) > 253 or not all(_HOST_LABEL_RE.fullmatch(label) for label in labels):
        return False
    if labels[-1].isdigit():
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
    return True


def validate_status_page_origin(value: str) -> str:
    """STATUS_PAGE_ORIGIN の形を確かめる。空は「自動更新なし」。正しくなければ SettingsError。"""
    if not value:
        return ""
    match = _STATUS_PAGE_ORIGIN_RE.fullmatch(value)
    port = match.group("port") if match else None
    if (not match or not _valid_origin_host(match.group("host"))
            or (port is not None and not 1 <= int(port) <= 65535)):
        raise SettingsError("STATUS_PAGE_ORIGIN の形が正しくありません（http(s)://ホスト(:ポート) だけを書いてください）")
    return value


def _status_page_origin(env: dict) -> str:
    return validate_status_page_origin(env.get("STATUS_PAGE_ORIGIN") or "")


def load_settings(env: dict | None = None, secrets_dir: str | Path | None = None) -> WorkerSettings:
    """環境変数と秘密のファイルを読む。足りなければ SettingsError で起動を止める。"""
    env = dict(os.environ if env is None else env)
    directory = Path(secrets_dir or env.get("WORKER_SECRETS_PATH") or DEFAULT_SECRETS_DIR)
    values = {name: _read_secret(directory, name) for name in SECRET_NAMES}
    if len(values["intake_api_key"]) < MIN_INTAKE_KEY_LENGTH:
        raise SettingsError(f"受付の鍵が短すぎます（{MIN_INTAKE_KEY_LENGTH}文字以上）: intake_api_key")

    return WorkerSettings(
        secrets=Secrets(**values),
        caption_api_url=env.get("CAPTION_API_URL") or DEFAULT_CAPTION_API_URL,
        drive_folder_id=env.get("DRIVE_FOLDER_ID") or DEFAULT_DRIVE_FOLDER_ID,
        jpy_per_usd=_float_env(env, "JPY_PER_USD", DEFAULT_JPY_PER_USD),
        db_path=env.get("WORKER_DB_PATH") or DEFAULT_DB_PATH,
        openai_api_base_url=(env.get("OPENAI_API_BASE_URL") or DEFAULT_OPENAI_API_BASE_URL).rstrip("/"),
        google_oauth_token_url=env.get("GOOGLE_OAUTH_TOKEN_URL") or DEFAULT_GOOGLE_OAUTH_TOKEN_URL,
        google_drive_api_base_url=(env.get("GOOGLE_DRIVE_API_BASE_URL") or DEFAULT_GOOGLE_DRIVE_API_BASE_URL).rstrip("/"),
        google_drive_upload_base_url=(env.get("GOOGLE_DRIVE_UPLOAD_BASE_URL") or DEFAULT_GOOGLE_DRIVE_UPLOAD_BASE_URL).rstrip("/"),
        google_docs_api_base_url=(env.get("GOOGLE_DOCS_API_BASE_URL") or DEFAULT_GOOGLE_DOCS_API_BASE_URL).rstrip("/"),
        pause_probe_interval_seconds=_float_env(env, "PAUSE_PROBE_INTERVAL_SECONDS", DEFAULT_PAUSE_PROBE_INTERVAL_SECONDS),
        pacer_interval_seconds=_float_env(env, "PACER_INTERVAL_SECONDS", DEFAULT_PACER_INTERVAL_SECONDS),
        status_page_origin=_status_page_origin(env),
    )
