import pytest

from tests.conftest import make_settings

ENV_VAR = "ALLOWED_TAGS"


def test_allowed_tags_parsed_from_comma_separated_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_VAR, "checkout, Auth ,, billing")
    assert make_settings().allowed_tags == ["checkout", "Auth", "billing"]


def test_allowed_tags_default_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_VAR, raising=False)
    assert make_settings().allowed_tags == []


def test_blank_allowed_tags_env_means_no_restriction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_VAR, "")
    assert make_settings().allowed_tags == []
