from __future__ import annotations

import os

from scripts.operator_identity import local_operator


def test_local_operator_matches_the_os_account():
    identity = local_operator()
    assert identity
    try:
        import pwd

        assert identity == pwd.getpwuid(os.getuid()).pw_name
    except ImportError, KeyError:
        import getpass

        assert identity == getpass.getuser()


def test_local_operator_ignores_a_spoofed_actor_environment(monkeypatch):
    try:
        import pwd

        expected = pwd.getpwuid(os.getuid()).pw_name
    except ImportError, KeyError:
        return
    monkeypatch.setenv("USER", "someone-else")
    monkeypatch.setenv("LOGNAME", "someone-else")
    monkeypatch.setenv("ADP_OPERATOR", "someone-else")
    monkeypatch.delenv("PLATFORM_IN_CONTAINER", raising=False)
    assert local_operator() == expected


def test_a_command_in_the_platform_image_names_the_operator_the_host_passed(monkeypatch):
    monkeypatch.setenv("PLATFORM_IN_CONTAINER", "1")
    monkeypatch.setenv("ADP_OPERATOR", "jdoe")

    assert local_operator() == "jdoe"
