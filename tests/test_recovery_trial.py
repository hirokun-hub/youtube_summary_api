"""E2E-002 の試し用の入れ物の片付け（tests/e2e/_recovery_trial.py）を、Docker を使わずに確かめる。"""

import pytest

from tests.e2e import _recovery_trial
from tests.e2e._recovery_trial import Trial


class FakeDocker:
    """`docker rm` を1回だけ失敗させる。消せた ID は、一覧から消える。"""

    def __init__(self, existing: set[str]):
        self.existing = set(existing)
        self.rm_calls: list[list[str]] = []
        self.fail_next_rm = True

    def __call__(self, *args: str, check: bool = True) -> str:
        if args[0] == "rm":
            ids = [a for a in args[1:] if a != "-f"]
            self.rm_calls.append(ids)
            if self.fail_next_rm:
                self.fail_next_rm = False
                if check:
                    raise AssertionError("docker rm が失敗しました")
                return ""
            self.existing -= set(ids)
            return ""
        if args[:2] == ("ps", "-aq"):
            return "\n".join(sorted(self.existing))
        raise NotImplementedError(args)


@pytest.fixture
def fake(monkeypatch):
    fake = FakeDocker({"id-a", "id-b", "other"})
    monkeypatch.setattr(_recovery_trial, "docker", fake)
    monkeypatch.setattr(_recovery_trial, "wsl", lambda *a, **k: "")
    return fake


def test_an_id_whose_first_removal_failed_is_retried_at_cleanup(fake):
    trial = Trial()
    trial.ids = {"blocker": "id-a", "fix": "id-b"}

    with pytest.raises(AssertionError):
        trial.remove("blocker")
    assert trial.ids["blocker"] == "id-a", "消せなかった ID を控えから外してはいけない"

    trial.cleanup()

    assert "id-a" in fake.rm_calls[-1] and "id-b" in fake.rm_calls[-1]
    assert fake.existing == {"other"}, "今回の ID だけが消える"
    assert trial.ids == {}


def test_cleanup_reports_ids_that_could_not_be_removed(fake):
    trial = Trial()
    trial.ids = {"fix": "id-b"}

    with pytest.raises(AssertionError, match="消せませんでした"):
        trial.cleanup()  # 最初の rm が失敗し、id-b が残る

    assert "other" in fake.existing
