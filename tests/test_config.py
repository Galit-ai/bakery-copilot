"""The local .env loader (app/config.py): a copy of .env.example must load as the README says."""
import os
import re

import pytest

from app import config

EXAMPLE = config.ROOT / ".env.example"
NAMES = re.findall(r"^#?\s*([A-Z_]+)=", EXAMPLE.read_text(encoding="utf-8"), re.M)


@pytest.fixture(autouse=True)
def _no_railway_variables(monkeypatch):
    """Whatever is in the developer's shell, these tests start from a machine that is not on Railway."""
    for name in [n for n in os.environ if n.startswith("RAILWAY_")]:
        monkeypatch.delenv(name)


def _clean_env(monkeypatch, names):
    # setenv first so monkeypatch records the original state and restores it after the test,
    # including removing variables the loader adds.
    for name in names:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


def test_copied_env_example_loads(monkeypatch):
    _clean_env(monkeypatch, NAMES)
    config._load_dotenv(EXAMPLE)
    s = config.load_settings()
    assert s.environment == "local"
    assert s.app_password == "change-me"
    assert s.database_url == "sqlite:///./local.db"
    assert s.history_limit == 20
    assert s.daily_cap_usd == 3.0
    assert s.anthropic_api_key is None  # the line holds only a comment


def test_quoted_value_keeps_its_hash(tmp_path, monkeypatch):
    _clean_env(monkeypatch, ["APP_PASSWORD", "TIMEZONE", "MODEL"])
    env = tmp_path / ".env"
    env.write_text('APP_PASSWORD="pa ss#word"   # team password\n'
                   "MODEL='claude-opus-5-5'\n"
                   "TIMEZONE=Asia/Jerusalem#not-a-comment\n", encoding="utf-8")
    config._load_dotenv(env)
    assert os.environ["APP_PASSWORD"] == "pa ss#word"
    assert os.environ["MODEL"] == "claude-opus-5-5"
    assert os.environ["TIMEZONE"] == "Asia/Jerusalem#not-a-comment"


# ---- no built-in password outside local (security audit F-03) ----------------------------------------------

_SETTINGS_VARS = ["APP_ENV", "APP_PASSWORD", "APP_SECRET", "ANTHROPIC_API_KEY", "MODEL_PROVIDER"]


def _fresh(monkeypatch):
    _clean_env(monkeypatch, _SETTINGS_VARS)
    for name in [n for n in os.environ if n.startswith("RAILWAY_")]:
        monkeypatch.delenv(name)


def _set_all(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "a-real-team-password")
    monkeypatch.setenv("APP_SECRET", "s" * 32)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")


def test_local_may_use_the_built_in_password(monkeypatch):
    _fresh(monkeypatch)
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("MODEL_PROVIDER", "fake")
    s = config.load_settings()
    assert s.app_password == "bakery" and s.is_local


@pytest.mark.parametrize("env", ["staging", "production"])
def test_deployed_environments_refuse_to_start_without_password_and_secret(monkeypatch, env):
    _fresh(monkeypatch)
    monkeypatch.setenv("APP_ENV", env)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    with pytest.raises(RuntimeError, match="APP_PASSWORD, APP_SECRET"):
        config.load_settings()


@pytest.mark.parametrize("env", ["staging", "production"])
def test_deployed_environments_start_when_everything_is_set(monkeypatch, env):
    _fresh(monkeypatch)
    _set_all(monkeypatch)
    monkeypatch.setenv("APP_ENV", env)
    s = config.load_settings()
    assert s.environment == env and s.app_password == "a-real-team-password" and not s.is_local


def test_unknown_app_env_is_an_error_not_a_silent_local(monkeypatch):
    _fresh(monkeypatch)
    monkeypatch.setenv("APP_ENV", "prod")
    with pytest.raises(RuntimeError, match="APP_ENV must be one of"):
        config.load_settings()


def test_running_on_railway_without_app_env_is_treated_as_deployed(monkeypatch):
    _fresh(monkeypatch)
    monkeypatch.setenv("RAILWAY_DEPLOYMENT_ID", "d-123")
    monkeypatch.setenv("MODEL_PROVIDER", "fake")
    with pytest.raises(RuntimeError, match="APP_PASSWORD, APP_SECRET"):  # forgotten APP_ENV must not mean "bakery"
        config.load_settings()
    _set_all(monkeypatch)
    s = config.load_settings()
    assert s.environment == "production" and not s.is_local


def test_a_railway_cli_login_on_a_developer_machine_does_not_count_as_deployed(monkeypatch):
    _fresh(monkeypatch)
    monkeypatch.setenv("RAILWAY_TOKEN", "t")
    monkeypatch.setenv("RAILWAY_API_TOKEN", "t")
    monkeypatch.setenv("RAILWAY_PROJECT_ID", "p")
    monkeypatch.setenv("MODEL_PROVIDER", "fake")
    s = config.load_settings()
    assert s.is_local and s.app_password == "bakery"
