"""Strict settings: booleans, integers, JSON lists, the public URL, allowed
hosts/origins and their derivation, serve-only problems and the CLI's
one-line configuration error."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import CHILD_PYTHONPATH

from controllerd import cli
from controllerd.config import ConfigError, Settings
from controllerd.urlpolicy import Authority, Origin, parse_authority, parse_origin

SRC = str(Path(__file__).resolve().parents[1] / "src")
SECRET = "s3cr3t-V4lue-zq81"  # must never appear in an error


def from_env(monkeypatch, **env) -> Settings:
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings.from_env()


def config_error(monkeypatch, **env) -> str:
    with pytest.raises(ConfigError) as err:
        from_env(monkeypatch, **env)
    return str(err.value)


# -- booleans --------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("1", True), ("true", True), ("TRUE", True), (" yes ", True), ("On", True),
    ("0", False), ("false", False), ("No", False), ("\toff\n", False), ("FALSE", False),
])
def test_boolean_spellings(monkeypatch, raw, expected):
    s = from_env(monkeypatch, CONTROLLERD_COOKIE_SECURE=raw, CONTROLLERD_IN_CONTAINER=raw,
                 CONTROLLERD_PUBLIC_URL="https://controllerd.example")
    assert s.cookie_secure is expected and s.in_container is expected


@pytest.mark.parametrize("raw", ["", "   "])
def test_empty_boolean_is_the_default(monkeypatch, raw):
    s = from_env(monkeypatch, CONTROLLERD_COOKIE_SECURE=raw, CONTROLLERD_IN_CONTAINER=raw, CONTROLLERD_CHECK_IMAGES=raw)
    assert s.cookie_secure is True and s.in_container is False and s.check_images is True


@pytest.mark.parametrize("name", ["CONTROLLERD_COOKIE_SECURE", "CONTROLLERD_IN_CONTAINER", "CONTROLLERD_CHECK_IMAGES",
                                  "CONTROLLERD_AI_AUTO_SUMMARIZE", "CONTROLLERD_AI_SUMMARIZE_REPOS"])
@pytest.mark.parametrize("raw", ["Y", "n", "2", "enable", "truee", SECRET])
def test_unrecognised_boolean_is_an_error_not_false(monkeypatch, name, raw):
    # Before: CONTROLLERD_COOKIE_SECURE=Y silently dropped Secure, and a typo
    # in CONTROLLERD_IN_CONTAINER disabled the don't-rebuild-yourself guard.
    msg = config_error(monkeypatch, **{name: raw})
    assert name in msg and "boolean" in msg
    assert len(raw) < 3 or raw not in msg  # (a letter or digit may occur in the text anyway)


# -- integers --------------------------------------------------------------------------------------

@pytest.mark.parametrize("name, raw, attr, value", [
    ("CONTROLLERD_CHECK_INTERVAL", "0", "check_interval", 0),
    ("CONTROLLERD_CHECK_INTERVAL", " 3600 ", "check_interval", 3600),
    ("CONTROLLERD_FETCH_TIMEOUT", "1", "fetch_timeout", 1),
    ("CONTROLLERD_SESSION_MAX_AGE", "60", "session_max_age", 60),
    ("CONTROLLERD_AI_MAX_PER_CHECK", "0", "ai_max_per_check", 0),
    ("CONTROLLERD_CHECK_INTERVAL", "", "check_interval", 3600),
    ("CONTROLLERD_SESSION_MAX_AGE", "", "session_max_age", 604800),
    ("CONTROLLERD_LOGIN_IPV6_PREFIX", "", "login_ipv6_prefix", 64),
    ("CONTROLLERD_LOGIN_IPV6_PREFIX", "32", "login_ipv6_prefix", 32),
    ("CONTROLLERD_LOGIN_IPV6_PREFIX", " 128 ", "login_ipv6_prefix", 128),
    # Stage 1a: the change-signal debounce.
    ("CONTROLLERD_SIGNAL_DEBOUNCE", "", "signal_debounce", 10),
    ("CONTROLLERD_SIGNAL_DEBOUNCE", "0", "signal_debounce", 0),
    ("CONTROLLERD_SIGNAL_DEBOUNCE", " 30 ", "signal_debounce", 30),
    ("CONTROLLERD_SIGNAL_DEBOUNCE", "3600", "signal_debounce", 3600),
    # Stage 1b: the ref watch's interval.
    ("CONTROLLERD_REF_WATCH_INTERVAL", "", "ref_watch_interval", 900),
    ("CONTROLLERD_REF_WATCH_INTERVAL", "0", "ref_watch_interval", 0),
    ("CONTROLLERD_REF_WATCH_INTERVAL", " 300 ", "ref_watch_interval", 300),
    ("CONTROLLERD_REF_WATCH_INTERVAL", "31536000", "ref_watch_interval", 31536000),
])
def test_integers(monkeypatch, name, raw, attr, value):
    assert getattr(from_env(monkeypatch, **{name: raw}), attr) == value


@pytest.mark.parametrize("name, raw", [
    ("CONTROLLERD_CHECK_INTERVAL", "-1"), ("CONTROLLERD_CHECK_INTERVAL", "1e3"), ("CONTROLLERD_CHECK_INTERVAL", "0x10"),
    ("CONTROLLERD_CHECK_INTERVAL", "3600s"), ("CONTROLLERD_CHECK_INTERVAL", "+5"), ("CONTROLLERD_CHECK_INTERVAL", "1_000"),
    ("CONTROLLERD_CHECK_INTERVAL", "9" * 40), ("CONTROLLERD_CHECK_INTERVAL", "٣"),  # a non-ASCII digit
    ("CONTROLLERD_FETCH_TIMEOUT", "0"), ("CONTROLLERD_SESSION_MAX_AGE", "59"),
    ("CONTROLLERD_SESSION_MAX_AGE", "999999999"), ("CONTROLLERD_AI_MAX_PER_CHECK", "1001"),
    ("CONTROLLERD_FETCH_TIMEOUT", SECRET),
    ("CONTROLLERD_LOGIN_IPV6_PREFIX", "31"), ("CONTROLLERD_LOGIN_IPV6_PREFIX", "129"),
    ("CONTROLLERD_LOGIN_IPV6_PREFIX", "/64"), ("CONTROLLERD_LOGIN_IPV6_PREFIX", "64.0"),
    ("CONTROLLERD_LOGIN_IPV6_PREFIX", "-64"), ("CONTROLLERD_LOGIN_IPV6_PREFIX", SECRET),
    ("CONTROLLERD_SIGNAL_DEBOUNCE", "-1"), ("CONTROLLERD_SIGNAL_DEBOUNCE", "3601"),
    ("CONTROLLERD_SIGNAL_DEBOUNCE", "1.5"), ("CONTROLLERD_SIGNAL_DEBOUNCE", "10s"),
    ("CONTROLLERD_SIGNAL_DEBOUNCE", "1e1"), ("CONTROLLERD_SIGNAL_DEBOUNCE", SECRET),
    ("CONTROLLERD_REF_WATCH_INTERVAL", "-1"), ("CONTROLLERD_REF_WATCH_INTERVAL", "31536001"),
    ("CONTROLLERD_REF_WATCH_INTERVAL", "15m"), ("CONTROLLERD_REF_WATCH_INTERVAL", "off"),
    ("CONTROLLERD_REF_WATCH_INTERVAL", SECRET),
])
def test_bad_integers_are_errors_without_the_value(monkeypatch, name, raw):
    msg = config_error(monkeypatch, **{name: raw})
    assert name in msg and "whole number" in msg
    assert len(raw) < 3 or raw not in msg  # (a short number may occur in the range given)


def test_check_interval_typo_in_the_env_file(tmp_path, monkeypatch):
    env = tmp_path / "ctl.env"
    env.write_text(f"CONTROLLERD_CHECK_INTERVAL={SECRET}\n")
    msg = config_error(monkeypatch, CONTROLLERD_ENV_FILE=str(env))
    assert "CONTROLLERD_CHECK_INTERVAL" in msg and SECRET not in msg


# -- JSON lists ------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, problem", [
    ("[controllerd.example]", "not valid JSON"),
    ('"controllerd.example"', "JSON array"),
    ('{"a": 1}', "JSON array"),
    ('["controllerd.example", 5]', "[1] must be a non-empty string"),
    ('["controllerd.example", ""]', "[1] must be a non-empty string"),
    ('[null]', "[0] must be a non-empty string"),
])
@pytest.mark.parametrize("name", ["CONTROLLERD_ALLOWED_HOSTS", "CONTROLLERD_ALLOWED_ORIGINS"])
def test_json_list_errors_name_the_variable(monkeypatch, name, raw, problem):
    msg = config_error(monkeypatch, **{name: raw})
    assert msg.startswith(name) and problem in msg
    assert "controllerd.example" not in msg


def test_json_list_error_never_shows_the_value(monkeypatch):
    msg = config_error(monkeypatch, CONTROLLERD_ALLOWED_HOSTS=f'["{SECRET}*"]')
    assert "CONTROLLERD_ALLOWED_HOSTS[0]" in msg and SECRET not in msg


# -- host authorities and origins -----------------------------------------------------------------

@pytest.mark.parametrize("raw, host, port", [
    ("controllerd.example", "controllerd.example", None),
    ("ControllerD.Example", "controllerd.example", None),
    ("controllerd.example.", "controllerd.example", None),  # one trailing dot
    ("controllerd.example:8443", "controllerd.example", 8443),
    ("CONTROLLERD.localhost:80", "controllerd.localhost", 80),
    ("localhost", "localhost", None),
    ("192.0.2.10", "192.0.2.10", None),
    ("192.0.2.10:8080", "192.0.2.10", 8080),
    ("[2001:DB8::0001]", "[2001:db8::1]", None),
    ("[2001:db8:0:0:0:0:0:1]:8443", "[2001:db8::1]", 8443),
    ("[::1]", "[::1]", None),
    ("xn--bcher-kva.example", "xn--bcher-kva.example", None),
    ("a-b.c-d.example:65535", "a-b.c-d.example", 65535),
])
def test_authority_normalization(raw, host, port):
    assert parse_authority(raw) == Authority(host, port)


@pytest.mark.parametrize("raw", [
    "", "*.example", "*", "controllerd.example..", "..example", ".example", "controllerd.example:",
    "controllerd.example:0", "controllerd.example:65536", "controllerd.example:80a", "controllerd.example:-1",
    "https://controllerd.example", "controllerd.example/", "controllerd.example/path", "user@controllerd.example",
    "2001:db8::1", "[2001:db8::1", "[not-ipv6]", "[fe80::1%eth0]", "[2001:db8::1]x", "under_score.example",
    "-lead.example", "trail-.example", "bücher.example", "a b.example", "1.2.3", "256.1.1.1", "010.0.0.1", "123",
    "controllerd.example:80:80", "a" * 64 + ".example",
])
def test_authority_rejects(raw):
    with pytest.raises(ValueError):
        parse_authority(raw)


@pytest.mark.parametrize("raw", ["0x7f000001", "0X7F000001", "0x7f.0.0.1", "127.1", "0177.0.0.1", "foo.123",
                                 "a.0x1f", "controllerd.0x", "foo.123.", "0x7f000001:8080"])
def test_authority_rejects_hosts_a_browser_reads_as_ipv4(raw):
    """Codex r4: a browser (WHATWG URL) reads a host whose last label is a
    number as IPv4 and rewrites it (0x7f000001 -> 127.0.0.1), so the Host
    it sends never matches the configured spelling."""
    with pytest.raises(ValueError):
        parse_authority(raw)


@pytest.mark.parametrize("raw, host", [("0x7f.example", "0x7f.example"), ("123.example", "123.example"),
                                       ("foo.123abc", "foo.123abc"), ("127.0.0.1", "127.0.0.1")])
def test_authority_allows_numbers_except_in_the_last_label(raw, host):
    assert parse_authority(raw).host == host


@pytest.mark.parametrize("name", ["CONTROLLERD_ALLOWED_HOSTS", "CONTROLLERD_ALLOWED_ORIGINS"])
def test_deeply_nested_json_list_is_a_config_error(monkeypatch, name):
    """Codex r6: the decoder's RecursionError escaped the ValueError handler
    (exit 1 with a traceback)."""
    message = config_error(monkeypatch, **{name: "[" * 100_000 + '"controllerd.example"' + "]" * 100_000})
    assert name in message and "not valid JSON" in message


def test_deeply_nested_json_list_cli_exits_2_with_one_line(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CONTROLLERD_")}
    env_file = tmp_path / "deep.env"  # too long for an environment variable (128 KiB)
    env_file.write_text("CONTROLLERD_ALLOWED_HOSTS=" + "[" * 100_000 + "]" * 100_000 + "\n")
    env.update(PYTHONPATH=CHILD_PYTHONPATH, CONTROLLERD_ENV_FILE=str(env_file))
    res = subprocess.run([sys.executable, "-m", "controllerd", "status"], env=env, capture_output=True, text=True,
                         timeout=60)
    assert res.returncode == 2
    assert res.stderr.strip().splitlines() == ["controllerd: configuration error: CONTROLLERD_ALLOWED_HOSTS is not valid "
                                               "JSON (expected an array of strings)"]


def test_public_url_with_a_hex_ipv4_host_is_refused(monkeypatch):
    message = config_error(monkeypatch, CONTROLLERD_PUBLIC_URL="http://0x7f000001:8080", CONTROLLERD_COOKIE_SECURE="0")
    assert "CONTROLLERD_PUBLIC_URL" in message and "0x7f" not in message


@pytest.mark.parametrize("raw, origin", [
    ("https://controllerd.example", Origin("https", "controllerd.example", 443)),
    ("HTTPS://Controllerd.Example", Origin("https", "controllerd.example", 443)),
    ("https://controllerd.example:443", Origin("https", "controllerd.example", 443)),
    ("http://controllerd.localhost:8080", Origin("http", "controllerd.localhost", 8080)),
    ("http://[::1]:8080", Origin("http", "[::1]", 8080)),
])
def test_origin_normalization(raw, origin):
    assert parse_origin(raw) == origin


@pytest.mark.parametrize("raw", [
    "null", "ftp://controllerd.example", "https://", "https://controllerd.example/", "https://controllerd.example/x",
    "https://controllerd.example?x", "https://controllerd.example#x", "https://u:p@controllerd.example",
    "https://*.example", "controllerd.example", "//controllerd.example", "https:controllerd.example",
])
def test_origin_rejects(raw):
    with pytest.raises(ValueError):
        parse_origin(raw)


def test_allowed_hosts_and_origins_from_env(monkeypatch):
    s = from_env(monkeypatch, CONTROLLERD_PUBLIC_URL="https://controllerd.example/",
                 CONTROLLERD_ALLOWED_HOSTS='["Controllerd.Example.", "alias.example:8443", "[::1]:8080"]',
                 CONTROLLERD_ALLOWED_ORIGINS='["https://controllerd.example/", "https://alias.example:8443"]',
                 CONTROLLERD_HOST_CHECK_MODE=" Report ")
    assert s.public_url == "https://controllerd.example"  # without the trailing slash
    assert s.hosts() == (Authority("controllerd.example", None), Authority("alias.example", 8443),
                         Authority("[::1]", 8080))
    assert s.origins() == (Origin("https", "controllerd.example", 443), Origin("https", "alias.example", 8443))
    assert s.host_check_mode == "report"
    assert s.serve_problems() == []


@pytest.mark.parametrize("name, raw", [
    ("CONTROLLERD_ALLOWED_HOSTS", '["controllerd.example", "CONTROLLERD.example."]'),
    ("CONTROLLERD_ALLOWED_HOSTS", '["[2001:db8::1]", "[2001:DB8:0::1]"]'),
    ("CONTROLLERD_ALLOWED_ORIGINS", '["https://controllerd.example", "https://controllerd.example:443/"]'),
])
def test_duplicates_after_normalization(monkeypatch, name, raw):
    msg = config_error(monkeypatch, **{name: raw})
    assert f"{name}[1] duplicates" in msg


@pytest.mark.parametrize("raw", ['["*.controllerd.example"]', '["https://controllerd.example"]',
                                 '["controllerd.example/x"]', '["user@controllerd.example"]'])
def test_host_entries_reject_wildcards_schemes_paths(monkeypatch, raw):
    msg = config_error(monkeypatch, CONTROLLERD_ALLOWED_HOSTS=raw)
    assert "CONTROLLERD_ALLOWED_HOSTS[0]" in msg and "controllerd.example" not in msg


def test_host_check_mode(monkeypatch):
    assert from_env(monkeypatch).host_check_mode == "enforce"
    assert from_env(monkeypatch, CONTROLLERD_HOST_CHECK_MODE="").host_check_mode == "enforce"
    msg = config_error(monkeypatch, CONTROLLERD_HOST_CHECK_MODE="audit")
    assert "CONTROLLERD_HOST_CHECK_MODE" in msg and "audit" not in msg


# -- the public URL --------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, stored", [
    ("", ""), ("https://controllerd.example", "https://controllerd.example"),
    ("https://controllerd.example/", "https://controllerd.example"),
    ("http://controllerd.localhost:8080/", "http://controllerd.localhost:8080"),
    ("https://controllerd.example:443", "https://controllerd.example"),
])
def test_public_url_is_validated_and_stored_without_slash(monkeypatch, raw, stored):
    assert from_env(monkeypatch, CONTROLLERD_PUBLIC_URL=raw, CONTROLLERD_COOKIE_SECURE="0").public_url == stored


@pytest.mark.parametrize("raw", ["controllerd.example", "https://controllerd.example/console",
                                 "https://controllerd.example/?x=1", "https://controllerd.example#top",
                                 f"https://{SECRET}@controllerd.example", "ftp://controllerd.example",
                                 "https://controllerd.example//"])
def test_bad_public_url(monkeypatch, raw):
    msg = config_error(monkeypatch, CONTROLLERD_PUBLIC_URL=raw)
    assert "CONTROLLERD_PUBLIC_URL" in msg and SECRET not in msg and "controllerd.example" not in msg


# -- derivation and serve-only checks -------------------------------------------------------------

def test_derived_from_the_public_url(monkeypatch):
    s = from_env(monkeypatch, CONTROLLERD_PUBLIC_URL="https://Controllerd.Example")
    assert s.allowed_hosts is None and s.allowed_origins is None
    assert s.hosts() == (Authority("controllerd.example", None),)
    assert s.origins() == (Origin("https", "controllerd.example", 443),)
    # An explicit non-default port is part of the Host browsers send.
    s = from_env(monkeypatch, CONTROLLERD_PUBLIC_URL="https://controllerd.example:8443")
    assert s.hosts() == (Authority("controllerd.example", 8443),)
    assert s.origins() == (Origin("https", "controllerd.example", 8443),)


def test_direct_origin_rule_without_a_public_url(monkeypatch):
    s = from_env(monkeypatch, CONTROLLERD_ALLOWED_HOSTS='["controllerd.localhost:8080"]')
    assert s.origins() is None  # the request's own scheme and Host
    assert s.serve_problems() == []


def test_neither_public_url_nor_hosts_is_a_serve_error_only(monkeypatch):
    s = from_env(monkeypatch)  # every other command still works
    problems = s.serve_problems()
    assert len(problems) == 1 and "CONTROLLERD_PUBLIC_URL" in problems[0] and "CONTROLLERD_ALLOWED_HOSTS" in problems[0]


def test_explicitly_empty_lists_are_serve_errors(monkeypatch):
    s = from_env(monkeypatch, CONTROLLERD_PUBLIC_URL="https://controllerd.example", CONTROLLERD_ALLOWED_HOSTS="[]")
    assert s.hosts() == () and any("CONTROLLERD_ALLOWED_HOSTS is empty" in p for p in s.serve_problems())
    s = from_env(monkeypatch, CONTROLLERD_PUBLIC_URL="", CONTROLLERD_ALLOWED_HOSTS='["controllerd.example"]',
                 CONTROLLERD_ALLOWED_ORIGINS="[]")
    assert any("CONTROLLERD_ALLOWED_ORIGINS is empty" in p for p in s.serve_problems())


def test_explicit_origins_must_include_the_public_origin(monkeypatch):
    msg = config_error(monkeypatch, CONTROLLERD_PUBLIC_URL="https://controllerd.example",
                       CONTROLLERD_ALLOWED_ORIGINS='["https://alias.example"]')
    assert "CONTROLLERD_ALLOWED_ORIGINS" in msg and "CONTROLLERD_PUBLIC_URL" in msg
    assert "alias.example" not in msg


def test_plain_http_public_url_needs_cookie_secure_off(monkeypatch):
    s = from_env(monkeypatch, CONTROLLERD_PUBLIC_URL="http://controllerd.localhost:8080")
    assert any("CONTROLLERD_COOKIE_SECURE=0" in p for p in s.serve_problems())
    s = from_env(monkeypatch, CONTROLLERD_PUBLIC_URL="http://controllerd.localhost:8080", CONTROLLERD_COOKIE_SECURE="1")
    assert any("CONTROLLERD_COOKIE_SECURE=0" in p for p in s.serve_problems())
    s = from_env(monkeypatch, CONTROLLERD_PUBLIC_URL="http://controllerd.localhost:8080", CONTROLLERD_COOKIE_SECURE="no")
    assert s.serve_problems() == [] and s.cookie_secure is False
    # Never downgraded because of the connection: https keeps Secure.
    monkeypatch.delenv("CONTROLLERD_COOKIE_SECURE")
    s = from_env(monkeypatch, CONTROLLERD_PUBLIC_URL="https://controllerd.example")
    assert s.cookie_secure is True and s.serve_problems() == []


def test_settings_built_directly_accept_strings_and_check_them(tmp_path):
    base = dict(compose_dir=tmp_path, data_dir=tmp_path, self_service="controllerd", in_container=False,
                public_url="https://controllerd.example", discord_webhook_url="", check_interval=0, fetch_timeout=30,
                cookie_secure=True, session_max_age=3600)
    s = Settings(**base, allowed_hosts=["Testserver"], allowed_origins=["https://controllerd.example/"])
    assert s.hosts() == (Authority("testserver", None),) and s.serve_problems() == []
    with pytest.raises(ConfigError):
        Settings(**base, allowed_hosts=["*.example"])
    with pytest.raises(ConfigError):
        Settings(**base, host_check_mode="off")
    s = Settings(**base, allowed_origins=["https://alias.example"])
    assert any("CONTROLLERD_ALLOWED_ORIGINS must include" in p for p in s.serve_problems())


def test_create_app_refuses_serve_problems(tmp_path):
    from controllerd.web import create_app

    s = Settings(compose_dir=tmp_path, data_dir=tmp_path / "data", self_service="controllerd", in_container=False,
                 public_url="", discord_webhook_url="", check_interval=0, fetch_timeout=30, cookie_secure=True,
                 session_max_age=3600)
    with pytest.raises(ConfigError):
        create_app(s, start_scheduler=False)


def test_env_example_values_parse(tmp_path, monkeypatch):
    """The commented examples in .env.example, uncommented, are valid settings."""
    root = Path(__file__).resolve().parents[1]
    lines = [line[2:] if line.startswith("# CONTROLLERD_") else line
             for line in (root / ".env.example").read_text().splitlines()]
    env = tmp_path / "example.env"
    env.write_text("\n".join(lines) + "\nCONTROLLERD_PUBLIC_URL=https://controllerd.example\n")
    s = from_env(monkeypatch, CONTROLLERD_ENV_FILE=str(env))
    assert s.hosts() == (Authority("controllerd.example", None), Authority("controllerd.localhost", 8080))
    assert s.origins() == (Origin("https", "controllerd.example", 443), Origin("http", "controllerd.localhost", 8080))
    assert s.host_check_mode == "report" and s.cookie_secure is True and s.serve_problems() == []
    assert (s.compose_env_mode, s.compose_env_passthrough, s.compose_project, s.compose_files) == (
        "inherit", ("APP_VERSION",), "zachs_stack", ("/opt/docker/docker-compose.yml",))


# -- the CLI ---------------------------------------------------------------------------------------

def test_cli_config_error_is_one_line_exit_2(monkeypatch, capsys):
    monkeypatch.setenv("CONTROLLERD_COOKIE_SECURE", SECRET)
    assert cli.main(["status", "--no-fetch"]) == 2
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err.startswith("controllerd: configuration error: CONTROLLERD_COOKIE_SECURE ")
    assert SECRET not in err and "Traceback" not in err


@pytest.mark.parametrize("argv", [["serve"], ["serve", "--host", "127.0.0.1", "--port", "1"]])
def test_serve_refuses_serve_only_problems(monkeypatch, capsys, argv):
    import uvicorn

    monkeypatch.setattr(uvicorn.Server, "run", lambda self: pytest.fail("serve started"))
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "CONTROLLERD_ALLOWED_HOSTS" in err


def test_serve_refuses_plain_http_with_secure_cookie(monkeypatch, capsys):
    import uvicorn

    monkeypatch.setattr(uvicorn.Server, "run", lambda self: pytest.fail("serve started"))
    monkeypatch.setenv("CONTROLLERD_PUBLIC_URL", "http://controllerd.localhost:8080")
    assert cli.main(["serve"]) == 2
    assert "CONTROLLERD_COOKIE_SECURE=0" in capsys.readouterr().err


def test_cli_config_error_in_a_real_process(tmp_path):
    import os

    env = {k: v for k, v in os.environ.items()}
    env.update(PYTHONPATH=CHILD_PYTHONPATH, CONTROLLERD_FETCH_TIMEOUT=SECRET)
    res = subprocess.run([sys.executable, "-m", "controllerd", "set-password"], env=env, capture_output=True,
                         text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert res.returncode == 2
    assert res.stderr.splitlines() == [
        "controllerd: configuration error: CONTROLLERD_FETCH_TIMEOUT must be a whole number from 1 to 86400"]
    assert SECRET not in res.stdout + res.stderr
