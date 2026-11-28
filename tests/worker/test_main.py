"""設計書001 step 6-2: 起動口（部品の組み立てと、秘密が足りないときに起動を止めること）。"""

from docs_worker import main as worker_main
from docs_worker.settings import SECRET_NAMES, load_settings


def _secrets(tmp_path):
    for name in SECRET_NAMES:
        (tmp_path / name).write_text("x" * 40, encoding="utf-8")
    return tmp_path


def test_main_build_wires_components(tmp_path):
    settings = load_settings(env={"WORKER_DB_PATH": str(tmp_path / "db" / "w.db")}, secrets_dir=_secrets(tmp_path))
    store, runner, app = worker_main.build(settings)
    assert (tmp_path / "db" / "w.db").exists()
    paths = {route.path for route in app.routes}
    assert {"/api/v1/jobs", "/", "/healthz"} <= paths


def test_main_stops_when_secret_missing(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("WORKER_SECRETS_PATH", str(tmp_path))  # 空のフォルダ
    assert worker_main.main() == 2
    assert "秘密のファイルがありません" in caplog.text
