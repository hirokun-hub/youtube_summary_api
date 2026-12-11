"""E2E-03（設計書002 step 1）：結果がログに残る。

実行環境：Windows の実機（導入の前に動かせる。導入したものは使わず、リポジトリのバッチを写して動かす）。ログは Windows のユーザーのフォルダにできるため。
試し用の入れ物を作って消す。本番の入れ物は調べる対象に入れない。7分ほどかかる。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_002_03_recovery_log.py -s
"""

import re

import pytest

from tests.e2e._recovery_trial import Trial

pytestmark = pytest.mark.e2e

IP_SHAPE = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
PATH_SHAPE = re.compile(r"[A-Za-z]:\\|\\[\w.$-]+\\|/[\w.-]+/")
SECRET_WORDS = re.compile(r"key|token|secret", flags=re.I)


@pytest.fixture
def trial():
    t = Trial()
    try:
        yield t
    finally:
        t.cleanup()


def test_e2e_002_03_what_was_started_and_what_failed_is_logged(trial):
    ids = trial.make_six()
    others = trial.others_snapshot()

    run = trial.run_batch(ids, ignore_names=(trial.name("6"),))

    assert run.code == 1
    run.assert_last_line_has_exit_code()
    # UTF-8 として読んで、日本語がそのままの文字で見つかる（文字化けが無い）
    assert f"起こした: {trial.name('1')}（1回目）" in run.text
    for key in "45":
        assert f"起こせなかった: {trial.name(key)}（3回" in run.text
    for key in "236":
        assert not [line for line in run.lines if trial.name(key) in line], f"{key} はログに出ないはず"

    # 起こすものが無い日も、そう残る
    nothing = trial.run_batch([trial.ids["1"]])
    assert nothing.code == 0
    nothing.assert_last_line_has_exit_code()
    assert "起こすものは無かった" in nothing.text

    assert trial.others_snapshot() == others


def test_e2e_002_03_docker_error_text_is_not_written_to_the_log(trial):
    # 何度起こしても失敗し、Docker のエラーの文に、命令の名前がそのまま入る。
    # 名前に IP の形の文字と鍵らしい文字を入れて、エラーの文がログに写っていないことを確かめる
    trial.create("leak", "--restart", "unless-stopped", command=("/no/such/203.0.113.7/secret-token-key",))
    trial.start("leak", expect_failure=True)
    error = trial.state("leak")["error"]
    for shape in (IP_SHAPE, PATH_SHAPE, SECRET_WORDS):
        assert shape.search(error), f"試しの前提：Docker のエラーの文に入っているはず: {shape.pattern}"
    others = trial.others_snapshot()

    run = trial.run_batch([trial.ids["leak"]])

    assert run.code == 1
    run.assert_last_line_has_exit_code()
    assert f"起こせなかった: {trial.name('leak')}（3回" in run.text
    assert not IP_SHAPE.search(run.text), "ログに IP の形の文字があります"
    assert not PATH_SHAPE.search(run.text), "ログにファイルのパスがあります"
    assert not SECRET_WORDS.search(run.text), "ログに鍵らしい文字があります"
    assert trial.others_snapshot() == others


def test_e2e_002_03_a_run_whose_log_could_not_be_written_is_not_reported_as_success(trial):
    trial.create("running", "--restart", "unless-stopped")
    trial.start("running")  # 起こすものが無い（ふつうなら番号 0）
    ids = [trial.ids["running"]]

    # ログのファイルを、ほかから書けないように開いたまま動かす
    locked = trial.run_loaded(ids, "$lock = [IO.File]::Open($LogPath, 'OpenOrCreate', 'ReadWrite', 'None')")
    assert locked["code"] == "10", "ログを書けなかったときは、番号に 10 を足す"

    normal = trial.run_loaded(ids, "")
    assert normal["code"] == "0"
    lines = normal["log"].splitlines()
    assert lines[0].endswith("開始") and "起こすものは無かった" in normal["log"]
    assert lines[-1].endswith("終わり: 番号 0")
