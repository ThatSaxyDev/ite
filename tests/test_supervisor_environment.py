from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

from ite.remote.host_identity import HostIdentity
from ite.remote.supervisor import HostSupervisor


def supervisor(base: Path) -> HostSupervisor:
    return HostSupervisor(HostIdentity(host_id="host", host_token="host-secret", api_url="https://api.example.test", name="test", platform="linux"), base_dir=base)


def test_tenant_environment_only_contains_allowlisted_platform_settings() -> None:
    with tempfile.TemporaryDirectory() as directory:
        host = supervisor(Path(directory))
        with patch.dict("os.environ", {
            "PATH": "/usr/bin", "LANG": "en_US.UTF-8", "DATABASE_URL": "secret-db",
            "GH_TOKEN": "operator-token", "GITHUB_TOKEN": "operator-token",
            "OPENROUTER_BUNDLED_API_KEY": "platform-key", "SSH_AUTH_SOCK": "/agent.sock",
            "PYTHONPATH": "/operator/python", "LD_PRELOAD": "/operator/lib.so",
        }, clear=True):
            env = host._build_child_env("user-a", "rt-a", "delegated-token", "bundled:model")
        assert env["PATH"] == "/usr/bin"
        assert env["HOME"] == str(host.user_home("user-a"))
        assert env["ITE_RUNTIME_TOKEN"] == "delegated-token"
        assert env["ITE_MODEL"] == "bundled:model"
        assert not ({"DATABASE_URL", "GH_TOKEN", "GITHUB_TOKEN", "OPENROUTER_BUNDLED_API_KEY", "SSH_AUTH_SOCK", "PYTHONPATH", "LD_PRELOAD"} & env.keys())
        assert "host-secret" not in env.values()


def test_privilege_drop_clears_groups_before_changing_identity() -> None:
    with tempfile.TemporaryDirectory() as directory:
        host = supervisor(Path(directory))
        calls = []
        with patch.object(host, "_isolation_available", return_value=True), \
             patch("os.setgroups", create=True, side_effect=lambda groups: calls.append(("groups", groups))), \
             patch("os.umask", side_effect=lambda value: calls.append(("umask", value))), \
             patch("os.setgid", side_effect=lambda value: calls.append(("gid", value))), \
             patch("os.setuid", side_effect=lambda value: calls.append(("uid", value))):
            host._preexec_for(210001)()
        assert calls == [("groups", []), ("umask", 0o077), ("gid", 210001), ("uid", 210001)]


def test_provision_refuses_to_spawn_without_uid_isolation() -> None:
    with tempfile.TemporaryDirectory() as directory:
        host = supervisor(Path(directory))
        with patch.object(host, "_isolation_available", return_value=False), \
             patch.object(host, "_spawn_child") as spawn, \
             patch.object(host, "_report_status") as report:
            host.provision(user_id="a", runtime_id="rt-a", token="fixture")
        spawn.assert_not_called()
        report.assert_called_once()
        assert report.call_args.args == ("rt-a", "failed")
        assert not (Path(directory) / "users").exists()
