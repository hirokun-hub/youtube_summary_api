"""設計書001 step 3-3: WorkerSettings（秘密のファイルが無い・空なら、値を出さずに起動を止める）。"""

import pytest

from docs_worker.settings import SECRET_NAMES, SettingsError, load_settings

SECRET_VALUE = "s3cr3t-VALUE-should-never-appear-0123456789"


@pytest.fixture
def secrets_dir(tmp_path):
    for name in SECRET_NAMES:
        (tmp_path / name).write_text(SECRET_VALUE + "\n", encoding="utf-8")
    return tmp_path


def test_settings_loads_secrets_and_defaults(secrets_dir):
    settings = load_settings(env={}, secrets_dir=secrets_dir)
    assert settings.secrets.intake_api_key == SECRET_VALUE  # 末尾の改行は落とす
    assert settings.caption_api_url == "http://api:10000/api/v1/summary"
    assert settings.jpy_per_usd == 155.0
    assert settings.db_path == "/app/data/worker/worker.db"
    assert settings.pause_probe_interval_seconds == 1800
    assert settings.pacer_interval_seconds == 60
    assert settings.openai_api_base_url == "https://api.openai.com"


def test_settings_env_overrides(secrets_dir):
    settings = load_settings(env={"JPY_PER_USD": "150", "OPENAI_API_BASE_URL": "http://stub:9000/",
                                  "PACER_INTERVAL_SECONDS": "2"}, secrets_dir=secrets_dir)
    assert settings.jpy_per_usd == 150
    assert settings.openai_api_base_url == "http://stub:9000"
    assert settings.pacer_interval_seconds == 2


@pytest.mark.parametrize("name", SECRET_NAMES)
def test_settings_missing_secret_stops_without_value(secrets_dir, name):
    (secrets_dir / name).unlink()
    with pytest.raises(SettingsError) as info:
        load_settings(env={}, secrets_dir=secrets_dir)
    assert name in str(info.value)
    assert SECRET_VALUE not in str(info.value)


@pytest.mark.parametrize("name", SECRET_NAMES)
def test_settings_empty_secret_stops_without_value(secrets_dir, name):
    (secrets_dir / name).write_text("  \n", encoding="utf-8")
    with pytest.raises(SettingsError) as info:
        load_settings(env={}, secrets_dir=secrets_dir)
    assert name in str(info.value)


def test_settings_short_intake_key_is_rejected(secrets_dir):
    (secrets_dir / "intake_api_key").write_text("short", encoding="utf-8")
    with pytest.raises(SettingsError) as info:
        load_settings(env={}, secrets_dir=secrets_dir)
    assert "short" not in str(info.value)


def test_settings_repr_hides_secrets(secrets_dir):
    settings = load_settings(env={}, secrets_dir=secrets_dir)
    assert SECRET_VALUE not in repr(settings)
    assert SECRET_VALUE not in str(settings.secrets)


def test_settings_bad_number_is_rejected(secrets_dir):
    with pytest.raises(SettingsError):
        load_settings(env={"JPY_PER_USD": "abc"}, secrets_dir=secrets_dir)
