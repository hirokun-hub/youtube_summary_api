"""E2E-02（設計書002 step 1）：起動に失敗した入れ物だけが起きる。

実行環境：デプロイ後（Windows の実機）。Docker Desktop と WSL2 のつなぎは、実機にしか無いため。
試し用の入れ物を作って消す。本番の入れ物は調べる対象に入れない。Windows にバッチのログができる。5分ほどかかる。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_002_02_start_failed_containers.py -s
"""

import re
import time

import pytest

from tests.e2e._recovery_trial import BATCH, Trial

pytestmark = pytest.mark.e2e

STOPPED = ("created", "exited")


@pytest.fixture
def trial():
    t = Trial()
    leftovers = t.leftovers()
    if leftovers:
        print(f"\n[前の実行の残り（消さない。ユーザーに伝える）] {leftovers}")
    try:
        yield t
    finally:
        t.cleanup()


def test_e2e_002_02_only_containers_that_failed_to_start_are_started(trial):
    ids = trial.make_six()
    before = {key: trial.state(key) for key in "123456"}
    others = trial.others_snapshot()

    run = trial.run_batch(ids, ignore_names=(trial.name("6"),))

    assert run.code == 1, "起こせなかったものがあるので、終わりの番号は 1"
    run.assert_last_line_has_exit_code()

    # 1 だけが起きていて、15秒たっても始まった時刻が変わらない
    first = trial.state("1")
    assert first["status"] == "running" and first["restarting"] == "false", first
    time.sleep(15)
    assert trial.state("1")["started_at"] == first["started_at"]

    # 2（再起動の設定が no）・3（手で止めた）・6（触らない一覧）は、止まったまま
    for key in "236":
        state = trial.state(key)
        assert state["status"] in STOPPED and state["started_at"] == before[key]["started_at"], (key, state)

    # 4（直らない）は起きない。5（起きてもすぐ終わる）は「起きた」と数えない。どちらも3回試す
    assert trial.state("4")["status"] in STOPPED
    for key in "45":
        assert f"起こせなかった: {trial.name(key)}（3回" in run.text
    assert f"起こした: {trial.name('5')}（" not in run.text

    assert trial.others_snapshot() == others, "試し用以外の入れ物が変わりました"


def test_e2e_002_02_docker_host_variable_does_not_change_the_target(trial):
    fix = trial.make_one_fixable()
    others = trial.others_snapshot()

    # 届かない相手を入れても、この PC の Docker Desktop に話しかける
    run = trial.run_batch(
        [fix],
        setup="$env:DOCKER_HOST = 'tcp://127.0.0.1:1'; $env:DOCKER_CONTEXT = 'no-such-context'",
    )

    assert run.code == 0
    assert f"起こした: {trial.name('fix')}（1回目）" in run.text
    assert trial.state("fix")["status"] == "running"
    assert trial.others_snapshot() == others


def test_e2e_002_02_unreadable_container_ends_with_3_and_starts_nothing(trial):
    fix = trial.make_one_fixable()
    others = trial.others_snapshot()

    run = trial.run_batch([fix, "f" * 64])  # 無い ID を混ぜる

    assert run.code == 3
    run.assert_last_line_has_exit_code()
    assert "調べられなかった" in run.text
    assert "起こすものは無かった" not in run.text
    assert trial.state("fix")["status"] == "created", "調べられなかったときは、何も起こさない"
    assert trial.others_snapshot() == others


def test_e2e_002_02_n8n_is_always_on_the_ignore_list():
    """n8n そのものは止めない・起こさない。引数なしの一覧に入っていることを、バッチの中身で確かめる。"""
    source = BATCH.read_text(encoding="utf-8-sig")
    found = re.search(r"^\$IgnoredNames = @\(([^)]*)\)", source, flags=re.M)
    assert found, "バッチに「触らない入れ物」の一覧がありません"
    assert "'n8n-n8n-1'" in found.group(1)
