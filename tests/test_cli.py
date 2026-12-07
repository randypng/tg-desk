import json
import os

import pytest

from tg_desk import cli
from tg_desk.config import ConfigError, Paths, load_api_credentials, parse_env_file


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith(("TG_DESK_", "TG_API_")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("TG_DESK_CONFIG_DIR", str(tmp_path / "cfg"))
    return tmp_path


def test_help_lists_every_command(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    for c in ["login", "dialogs", "unread", "read", "send", "reply", "join", "leave", "search-chats", "me", "watch", "add-contact"]:
        assert c in out


@pytest.mark.parametrize("cmd", [
    ["me"], ["dialogs"], ["unread"], ["read", "@x"], ["send", "@x", "hi"], ["reply", "@x", "1", "hi"],
    ["join", "@x"], ["leave", "@x"], ["search-chats", "q"], ["login"], ["add-contact", "@x"],
])
def test_every_command_accepts_account_and_errors_cleanly_without_env_file(env, capsys, cmd):
    rc = cli.main([cmd[0], "--account", "alice", *cmd[1:]])
    err = capsys.readouterr().err
    assert rc == 2
    assert "credentials not found" in err and "Traceback" not in err


def test_account_required(env, capsys):
    assert cli.main(["me"]) == 2
    assert "--account" in capsys.readouterr().err


def test_bad_account_name(env, capsys):
    assert cli.main(["me", "--account", "../x"]) == 2


def test_dry_run_needs_no_credentials_and_logs_nothing(env, capsys):
    rc = cli.main(["send", "--account", "alice", "@room", "hello", "--dry-run"])
    assert rc == 0
    assert "DRY RUN" in capsys.readouterr().out
    assert not (env / "cfg" / "logs").exists()


def test_dry_run_reports_wait_and_cap_from_log(env, capsys, monkeypatch):
    from tg_desk.config import Limits
    from tg_desk.pacing import Pacer
    p = Pacer("alice", env / "cfg" / "logs", Limits())
    p.record("send", "@room", 1, "ok", "x")
    cli.main(["send", "--account", "alice", "@room", "hello", "--dry-run", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["ready"] is False and data["wait_seconds"] > 0 and data["sent_24h"] == 1
    rc = cli.main(["send", "--account", "alice", "@room", "hello", "--dry-run", "--daily-cap", "1"])
    assert rc == 5


def test_env_file_parsing_and_secret_not_leaked(env, capsys, monkeypatch):
    paths = Paths.from_env()
    paths.env_file.parent.mkdir(parents=True)
    paths.env_file.write_text("# c\nTG_API_ID=12345\nTG_API_HASH='abcdef0123456789'\n")
    os.chmod(paths.env_file, 0o644)
    assert load_api_credentials(paths) == (12345, "abcdef0123456789")
    assert oct(paths.env_file.stat().st_mode & 0o777) == "0o600"  # tightened automatically


def test_env_file_missing_fields(env):
    paths = Paths.from_env()
    paths.env_file.parent.mkdir(parents=True)
    paths.env_file.write_text("TG_API_ID=1\n")
    with pytest.raises(ConfigError):
        load_api_credentials(paths)


def test_paths_default_and_override(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith("TG_DESK_"):
            monkeypatch.delenv(k)
    assert str(Paths.from_env().config_dir).endswith(".config/tg-desk")
    monkeypatch.setenv("TG_DESK_LOG_DIR", str(tmp_path / "L"))
    assert Paths.from_env().log_dir == tmp_path / "L"


def test_message_file_and_missing_text(env, tmp_path, capsys):
    f = tmp_path / "m.txt"
    f.write_text("from file\n")
    assert cli.main(["send", "--account", "a", "@r", "--file", str(f), "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["text_chars"] == 9
    assert cli.main(["send", "--account", "a", "@r", "--dry-run"]) == 2


def test_proxy_parsing(monkeypatch):
    from tg_desk.config import proxy_from_env
    monkeypatch.delenv("TG_DESK_PROXY", raising=False)
    assert proxy_from_env() is None
    monkeypatch.setenv("TG_DESK_PROXY", "http://127.0.0.1:8791")
    assert proxy_from_env() == ("http", "127.0.0.1", 8791)
    monkeypatch.setenv("TG_DESK_PROXY", "socks5://u:p%40ss@h.example:1080")
    assert proxy_from_env() == ("socks5", "h.example", 1080, True, "u", "p@ss")
    monkeypatch.setenv("TG_DESK_PROXY", "nonsense")
    with pytest.raises(ConfigError):
        proxy_from_env()


def test_add_contact_parses_flags_and_dry_run_still_needs_credentials(env, capsys):
    # --dry-run for add-contact still talks to Telegram (it only skips the add), so credentials are required.
    rc = cli.main(["add-contact", "--account", "alice", "@bobexample", "--first", "Sam", "--last", "G", "--dry-run"])
    err = capsys.readouterr().err
    assert rc == 2 and "credentials not found" in err
    with pytest.raises(SystemExit):
        cli.main(["add-contact", "--help"])
    assert "--dry-run" in capsys.readouterr().out
