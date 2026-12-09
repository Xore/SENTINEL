"""Tests for collector.validation — the shared bounded-identifier rules (#49)
and the `host` configuration section that uses them (#31, #50)."""
from __future__ import annotations

import pytest

from collector import validation
from collector.config import ConfigError, load_settings


class TestValidators:
    @pytest.mark.parametrize("value", ["a", "root", "web-01", "x" * 63])
    def test_target_id_accepts_dns_labels(self, value):
        assert validation.validate_target_id(value) == value

    @pytest.mark.parametrize("value", ["", "Root", "-a", "a-", "a_b", "x" * 64, "a.b", "site-a\n"])
    def test_target_id_rejects_everything_else(self, value):
        with pytest.raises(ValueError, match="target_id"):
            validation.validate_target_id(value)

    def test_dns_label_error_names_the_field(self):
        with pytest.raises(ValueError, match="site_id"):
            validation.validate_dns_label("Site-A", "site_id")

    @pytest.mark.parametrize(
        ("func", "value"),
        [
            (validation.validate_interface, "eth0\n"),
            (validation.validate_interface, "a" * (validation.MAX_IFNAME_LEN + 1)),
            (validation.validate_mount_path, "/mnt\x00x"),
            (validation.validate_process_name, "p" * (validation.MAX_COMM_LEN + 1)),
            (validation.validate_service_name, "-x.service"),
        ],
    )
    def test_bounded_values_reject_unsafe_input(self, func, value):
        with pytest.raises(ValueError):
            func(value)

    def test_checks_share_the_config_rule(self):
        # The duplicated module-private validators removed by #49 must not
        # come back; every host module now uses collector.validation.
        from collector.checks import (  # pylint: disable=import-outside-toplevel
            host_process,
            host_service,
        )

        assert not hasattr(host_process, "_TARGET_ID_RE")
        assert not hasattr(host_service, "_TARGET_ID_RE")


class TestHostConfig:
    def test_defaults(self):
        host = load_settings(collector_id="c").host
        assert host.enabled and host.cpu and host.memory and host.load
        assert [(d.target_id, d.path) for d in host.disks] == [("root", "/")]
        assert host.interfaces == [] and host.processes == [] and host.services == []

    def test_disk_requires_target_id(self):
        with pytest.raises(ConfigError, match="target_id"):
            load_settings(collector_id="c", host={"disks": [{"path": "/srv"}]})

    def test_duplicate_disk_target_id_rejected(self):
        disks = [{"target_id": "d", "path": "/a"}, {"target_id": "d", "path": "/b"}]
        with pytest.raises(ConfigError, match="duplicate target_id"):
            load_settings(collector_id="c", host={"disks": disks})

    def test_disk_cap(self):
        disks = [{"target_id": f"d{i}", "path": f"/m{i}"} for i in range(17)]
        with pytest.raises(ConfigError, match="at most 16"):
            load_settings(collector_id="c", host={"disks": disks})

    def test_interface_cap_and_uniqueness(self):
        with pytest.raises(ConfigError, match="at most 8"):
            load_settings(collector_id="c", host={"interfaces": [f"eth{i}" for i in range(9)]})
        with pytest.raises(ConfigError, match="duplicate"):
            load_settings(collector_id="c", host={"interfaces": ["eth0", "eth0"]})

    def test_invalid_interface_rejected(self):
        with pytest.raises(ConfigError, match="interface"):
            load_settings(collector_id="c", host={"interfaces": ["eth 0"]})

    def test_process_and_service_entries_validated(self):
        with pytest.raises(ConfigError, match="process_name"):
            load_settings(
                collector_id="c",
                host={"processes": [{"target_id": "p", "process_name": "x" * 16}]},
            )
        with pytest.raises(ConfigError, match="service_name"):
            load_settings(
                collector_id="c",
                host={"services": [{"target_id": "s", "service_name": "--force"}]},
            )

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "c")
        monkeypatch.setenv("HOST__CPU", "false")
        assert load_settings().host.cpu is False

    def test_non_finite_timeout_rejected(self):
        with pytest.raises(ConfigError, match="timeout_s"):
            load_settings(collector_id="c", host={"service_timeout_s": float("inf")})
