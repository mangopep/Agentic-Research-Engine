import subprocess
from pathlib import Path

import pytest

import check_commits

EMAIL = "dev@example.com"
SIGNED = f"Signed-off-by: Dev <{EMAIL}>"


@pytest.mark.parametrize("subject", ["feat: add parser", "fix(core)!: reject empty input", "ci: pin actions"])
def test_accepts_conventional_signed_message(subject: str) -> None:
    assert check_commits.check_message(f"{subject}\n\n{SIGNED}\n", EMAIL) == []


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("", "empty"),
        (f"Added stuff\n\n{SIGNED}", "type(scope): summary"),
        (f"feat:missing space\n\n{SIGNED}", "type(scope): summary"),
        (f"feat: {'x' * 80}\n\n{SIGNED}", "the limit is 72"),
        (f"feat: add parser\nbody without blank line\n\n{SIGNED}", "blank line"),
        ("feat: add parser", "git commit -s"),
        ("feat: add parser\n\nSigned-off-by: Other <other@example.com>", "git commit -s"),
    ],
)
def test_reports_broken_rule(message: str, expected: str) -> None:
    assert any(expected in problem for problem in check_commits.check_message(message, EMAIL))


def test_comments_and_verbose_diff_are_ignored() -> None:
    scissors = "# ------------------------ >8 ------------------------"
    raw = f"feat: add parser\n# comment\n{scissors}\n+Signed-off-by: x <y@z>"
    assert check_commits.strip_comments(raw) == "feat: add parser"


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    # Isolate from the developer's git configuration and any enclosing hook.
    for name in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Dev")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", EMAIL)
    subprocess.run(["git", "init", "-q"], check=True)
    return tmp_path


def commit(*args: str) -> None:
    subprocess.run(["git", "commit", "-q", "--allow-empty", *args], check=True)


def test_range_passes_for_signed_history(repository: Path) -> None:
    commit("-s", "-m", "feat: first")
    assert check_commits.main(["--range", "HEAD"]) == 0


def test_range_names_the_offending_commit(repository: Path, capsys: pytest.CaptureFixture[str]) -> None:
    commit("-s", "-m", "feat: first")
    commit("-m", "fix: unsigned")
    sha = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout[:9]
    assert check_commits.main(["--range", "HEAD"]) == 1
    assert f"{sha}: missing 'Signed-off-by'" in capsys.readouterr().err


@pytest.mark.parametrize("revisions", ["no-such-ref", "HEAD..HEAD"])
def test_unusable_range_fails(repository: Path, revisions: str) -> None:
    commit("-s", "-m", "feat: first")
    assert check_commits.main(["--range", revisions]) == 1


def test_message_file_mode(repository: Path) -> None:
    message = repository / "MSG"
    message.write_text(f"feat: add parser\n\n{SIGNED}\n", encoding="utf-8")
    assert check_commits.main([str(message)]) == 0


DEPENDABOT = "49699333+dependabot[bot]@users.noreply.github.com"


def signed(email: str) -> str:
    return f"ci: bump an action\n\nSigned-off-by: someone <{email}>\n"


def test_dependabot_sign_off_pair_is_accepted() -> None:
    assert check_commits.check_message(signed("support@github.com"), DEPENDABOT) == []


@pytest.mark.parametrize(
    ("signer", "author"),
    [
        ("support@github.com", "dev@example.com"),
        ("support@github.com", "1+dependabot[bot]@users.noreply.github.com"),
        ("dev@example.com", DEPENDABOT),
    ],
)
def test_dependabot_exception_is_not_wider_than_the_pair(signer: str, author: str) -> None:
    assert check_commits.check_message(signed(signer), author) != []


def test_dependabot_without_sign_off_is_rejected() -> None:
    assert check_commits.check_message("ci: bump an action\n", DEPENDABOT) != []


LONG = "build: bump a-package-with-a-very-long-name from 100.200.300 to 100.200.301"


def test_dependabot_subject_may_exceed_the_limit() -> None:
    assert len(LONG) > check_commits.MAX_SUBJECT
    message = f"{LONG}\n\nSigned-off-by: dependabot[bot] <support@github.com>\n"
    assert check_commits.check_message(message, DEPENDABOT) == []


@pytest.mark.parametrize(
    ("signer", "author"), [(EMAIL, EMAIL), ("support@github.com", EMAIL), (EMAIL, DEPENDABOT)]
)
def test_long_subject_is_rejected_for_everyone_else(signer: str, author: str) -> None:
    message = f"{LONG}\n\nSigned-off-by: someone <{signer}>\n"
    assert any("the limit is" in problem for problem in check_commits.check_message(message, author))


def test_dependabot_subject_must_still_be_conventional() -> None:
    assert check_commits.check_message(signed("support@github.com").replace("ci: ", ""), DEPENDABOT) != []
