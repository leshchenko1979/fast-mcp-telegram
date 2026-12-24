"""Honest PROJECT_ROOT resolution and the missing-credential error message.

``PROJECT_ROOT = Path(__file__).resolve().parents[2]`` used to resolve inside
``site-packages`` in a wheel / uvx install, so the API_ID-missing error told
users to edit ``.env`` in a directory they must never touch.  These tests pin
the resolver to "the repo root only when ``pyproject.toml`` is there" and pin
the error message to the paths the loader actually searches.
"""

from pathlib import Path

import pytest

from src.client import connection
from src.config import server_config


def _pin_project_root(monkeypatch, root: Path | None) -> None:
    """Point both modules at *root*.

    ``connection`` imported ``PROJECT_ROOT`` by value, so patching
    ``server_config`` alone would leave the message on the old value.
    """
    monkeypatch.setattr(server_config, "PROJECT_ROOT", root)
    monkeypatch.setattr(connection, "PROJECT_ROOT", root)


def test_project_root_is_none_when_pyproject_is_absent(tmp_path, monkeypatch):
    """A candidate without pyproject.toml is not a project root (site-packages)."""
    installed = tmp_path / "site-packages" / "src" / "config" / "server_config.py"
    monkeypatch.setattr(server_config, "__file__", str(installed))
    assert server_config._resolve_project_root() is None


def test_resolver_returns_the_root_when_pyproject_toml_exists(tmp_path, monkeypatch):
    """A checkout (pyproject.toml present two levels up) IS a project root."""
    checkout = tmp_path / "repo"
    (checkout / "src" / "config").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    monkeypatch.setattr(
        server_config,
        "__file__",
        str(checkout / "src" / "config" / "server_config.py"),
    )
    assert server_config._resolve_project_root() == checkout.resolve()


def test_no_project_root_offers_only_cwd_files(tmp_path, monkeypatch):
    """With PROJECT_ROOT=None the searched list is just the cwd pair."""
    _pin_project_root(monkeypatch, None)
    assert server_config.env_files_searched() == (".env", ".env.local")


def test_env_files_searched_uses_the_root_when_present(tmp_path, monkeypatch):
    """A real root contributes root .env/.env.local ahead of the cwd files."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    _pin_project_root(monkeypatch, tmp_path)
    assert server_config.env_files_searched() == (
        str(tmp_path / ".env"),
        str(tmp_path / ".env.local"),
        ".env",
        ".env.local",
    )


def test_missing_credential_message_says_no_project_root(monkeypatch, tmp_path):
    """Installed-package case: say so, and still list the searched paths."""
    _pin_project_root(monkeypatch, None)
    monkeypatch.chdir(tmp_path)

    message = connection._missing_credential_message("API_ID")

    assert "no project root was found" in message
    assert "installed package" in message
    assert "API_ID" in message
    assert ".env, .env.local" in message
    assert "site-packages" not in message
    assert str(Path.cwd()) in message


def test_missing_credential_message_names_the_root_env(monkeypatch, tmp_path):
    """Repo checkout case: name the root's .env path users should edit."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    _pin_project_root(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)

    message = connection._missing_credential_message("API_HASH")

    assert "no project root was found" not in message
    assert "API_HASH" in message
    assert str(tmp_path / ".env") in message
    assert str(tmp_path / ".env.local") in message
    assert "relative paths resolve against the server process cwd" in message


@pytest.mark.parametrize("name", ["API_ID", "API_HASH"])
def test_missing_credential_message_mentions_restart(monkeypatch, tmp_path, name):
    """Both credential error strings ask for a restart after the fix."""
    _pin_project_root(monkeypatch, None)
    monkeypatch.chdir(tmp_path)
    assert "restart the MCP server" in connection._missing_credential_message(name)
