"""Configuration tests: .env loading, validation, fail-fast behaviour."""

from __future__ import annotations

import os

import pytest

from repoforge import config


def test_dotenv_parses_values_quotes_and_comments(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        '# comment\nA=1\nB="two words"\nC=\'three\'\n\nBROKEN LINE WITHOUT EQUALS\n',
        encoding="utf-8",
    )
    for key in ("A", "B", "C"):
        monkeypatch.delenv(key, raising=False)

    config.load_dotenv(env_file)

    assert os.environ["A"] == "1"
    assert os.environ["B"] == "two words"
    assert os.environ["C"] == "three"


def test_dotenv_never_overrides_real_environment(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("REPOFORGE_DOTENV_KEY=from_file\n", encoding="utf-8")
    monkeypatch.setenv("REPOFORGE_DOTENV_KEY", "from_environment")

    config.load_dotenv(env_file)

    assert os.environ["REPOFORGE_DOTENV_KEY"] == "from_environment"


def test_load_settings_reads_configuration(monkeypatch):
    monkeypatch.setenv("REPO_URL", "https://github.com/colinhacks/zod.git")
    monkeypatch.setenv("REPO_NAME", "colinhacks/zod")
    monkeypatch.setenv("BASE_COMMIT", "a" * 40)

    settings = config.load_settings()

    assert settings.repo_url.endswith("zod.git")
    assert settings.repo_name == "colinhacks/zod"
    assert settings.base_commit == "a" * 40
    assert settings.num_tasks <= settings.num_candidates


def test_missing_required_setting_fails_with_actionable_message(monkeypatch):
    monkeypatch.delenv("REPO_URL", raising=False)

    with pytest.raises(RuntimeError, match="REPO_URL.*\\.env"):
        config.load_settings()


def test_malformed_commit_is_rejected(monkeypatch):
    monkeypatch.setenv("BASE_COMMIT", "not-a-hash")

    with pytest.raises(ValueError, match="40-char"):
        config.load_settings()


def test_repository_outside_allowlist_is_rejected(monkeypatch):
    monkeypatch.setenv("REPO_NAME", "evil/not-permitted")
    monkeypatch.setenv("REPO_URL", "https://github.com/evil/not-permitted.git")
    monkeypatch.setenv("ALLOWED_REPOSITORIES", "pallets/click,colinhacks/zod")

    with pytest.raises(ValueError, match="not in ALLOWED_REPOSITORIES"):
        config.load_settings()


def test_base_commit_or_tag_is_required(monkeypatch):
    monkeypatch.setenv("BASE_COMMIT", "")
    monkeypatch.setenv("REPO_TAG", "")

    with pytest.raises(ValueError, match="BASE_COMMIT.*REPO_TAG"):
        config.load_settings()


def test_task_counts_must_be_consistent(monkeypatch):
    monkeypatch.setenv("NUM_CANDIDATES", "3")
    monkeypatch.setenv("NUM_TASKS", "5")

    with pytest.raises(ValueError, match="NUM_TASKS cannot exceed"):
        config.load_settings()
