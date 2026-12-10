"""CONTROLLERD_TRUSTED_PROXIES (issue #12 stage 2b): a strict JSON array of
IP addresses, CIDRs and compose:<project>/<service>@<network> selectors."""

import dataclasses
import ipaddress
import json

import pytest

from controllerd.config import ComposeSelector, ConfigError, Settings, parse_trusted_proxies

NAME = "CONTROLLERD_TRUSTED_PROXIES"


def test_default_trusts_nobody(monkeypatch):
    monkeypatch.delenv(NAME, raising=False)
    assert Settings.from_env().trusted_proxies == ()
    for raw in ("", "  ", "[]"):
        monkeypatch.setenv(NAME, raw)
        assert Settings.from_env().trusted_proxies == ()


def test_valid_entries_in_canonical_form(monkeypatch):
    raw = json.dumps(["10.0.0.7", "::ffff:192.0.2.9", "2001:DB8::1", "172.18.0.0/16", "2001:db8:1::/48",
                      "::ffff:198.51.100.0/120", "compose:zachs_stack/haproxy_server@zachs_stack_default",
                      "compose:qual-1/qproxy@qual-1_default"])
    monkeypatch.setenv(NAME, raw)
    got = Settings.from_env().trusted_proxies
    assert got == (
        ipaddress.IPv4Address("10.0.0.7"),
        ipaddress.IPv4Address("192.0.2.9"),  # IPv4-mapped counts as IPv4
        ipaddress.IPv6Address("2001:db8::1"),
        ipaddress.IPv4Network("172.18.0.0/16"),
        ipaddress.IPv6Network("2001:db8:1::/48"),
        ipaddress.IPv4Network("198.51.100.0/24"),  # a mapped range as IPv4
        ComposeSelector("zachs_stack", "haproxy_server", "zachs_stack_default"),
        ComposeSelector("qual-1", "qproxy", "qual-1_default"),
    )
    assert str(got[6]) == "compose:zachs_stack/haproxy_server@zachs_stack_default"


def test_settings_built_directly_are_parsed_and_survive_replace(settings):
    s = dataclasses.replace(settings, trusted_proxies=["10.0.0.1", "compose:p/s@n"])
    assert s.trusted_proxies == (ipaddress.IPv4Address("10.0.0.1"), ComposeSelector("p", "s", "n"))
    again = dataclasses.replace(s)
    assert again.trusted_proxies == s.trusted_proxies


@pytest.mark.parametrize("entries, index, words", [
    (["10.0.0.1", "10.0.0.1"], 1, "duplicates"),
    (["10.0.0.1", "::ffff:10.0.0.1"], 1, "duplicates"),
    (["2001:db8::1", "2001:DB8:0::1"], 1, "duplicates"),
    (["10.0.0.1", "10.0.0.1/32"], 1, "duplicates"),
    (["10.0.0.0/8", "::ffff:10.0.0.0/104"], 1, "duplicates"),
    (["compose:p/s@n", "compose:p/s@n"], 1, "duplicates"),
    ([""], 0, "non-empty string"),
    ([5], 0, "non-empty string"),
    ([None], 0, "non-empty string"),
    (["10.0.0.0/8 "], 0, "CIDR"),
    ([" 10.0.0.1"], 0, "IP address"),
    (["10.0.0.1/8"], 0, "no host bits"),  # host bits set
    (["10.0.0.0/255.0.0.0"], 0, "CIDR"),  # a netmask, not a prefix length
    (["10.0.0.0/33"], 0, "CIDR"),
    (["10.0.0.1:8080"], 0, "IP address"),
    (["[::1]"], 0, "IP address"),
    (["fe80::1%eth0"], 0, "IP address"),
    (["010.0.0.1"], 0, "IP address"),
    (["10.0.0.1,10.0.0.2"], 0, "IP address"),
    (["haproxy"], 0, "IP address"),
    (["*"], 0, "IP address"),
    (["10.0.0.*"], 0, "IP address"),
    (["compose:"], 0, "selector"),
    (["compose:p/s"], 0, "selector"),
    (["compose:p@n"], 0, "selector"),
    (["compose:p/s@n@m"], 0, "network"),
    (["compose:p/s/t@n"], 0, "selector"),
    (["compose:*/s@n"], 0, "project"),
    (["compose:Zachs/s@n"], 0, "project"),
    (["compose:p/*@n"], 0, "service"),
    (["compose:p/hap?roxy@n"], 0, "service"),
    (["compose:p/s@*"], 0, "network"),
    (["compose:p/s@net work"], 0, "network"),
    (["compose:p/s@"], 0, "network"),
    (["compose:/s@n"], 0, "project"),
    (["compose: p/s@n"], 0, "project"),
])
def test_invalid_entries_are_refused_by_index(entries, index, words):
    with pytest.raises(ConfigError) as exc:
        parse_trusted_proxies(entries)
    msg = str(exc.value)
    assert msg.startswith(f"{NAME}[{index}]") and words in msg
    generic = msg.replace("compose:<project>/<service>@<network>", "")
    for entry in entries:  # never the value
        if isinstance(entry, str) and len(entry) > 3:
            assert entry not in generic


@pytest.mark.parametrize("raw", ['"10.0.0.1"', '{"a": "10.0.0.1"}', "10.0.0.1", "[10]", '["10.0.0.1",]',
                                 '[["10.0.0.1"]]'])
def test_not_a_json_array_of_strings(monkeypatch, raw):
    monkeypatch.setenv(NAME, raw)
    with pytest.raises(ConfigError) as exc:
        Settings.from_env()
    assert NAME in str(exc.value)


def test_deep_json_is_a_named_error(monkeypatch, tmp_path):
    # In the env file: one environment variable is capped at 128 KiB.
    env = tmp_path / "deep.env"
    env.write_text(f"{NAME}=" + "[" * 100000 + "]" * 100000 + "\n")
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(env))
    with pytest.raises(ConfigError) as exc:
        Settings.from_env()
    assert NAME in str(exc.value)


def test_the_setting_is_one_of_controllerds_own_names():
    from controllerd.config import CONTROLLERD_NAMES

    assert NAME in CONTROLLERD_NAMES


def test_parsing_needs_only_the_standard_library():
    import controllerd.config as config

    assert "starlette" not in config.__dict__ and "fastapi" not in config.__dict__
