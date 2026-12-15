"""Tests for collector.config — pydantic schema, layered loader, SIGHUP."""

from __future__ import annotations

import asyncio
import signal

import pytest

from collector.config import (
    CONFIG_ENV_VAR,
    SPOOL_MAX_AGE_S,
    SPOOL_MAX_BYTES,
    CollectorSettings,
    ConfigError,
    install_sighup_reload,
    load_settings,
)
from collector.utils import thread_pool


class TestDefaults:
    def test_minimal_valid(self, settings):
        assert settings.collector_id == "test-collector"
        assert settings.site_id == "default"
        assert settings.scan_level_max == 2
        assert settings.backend.url.startswith("https://")
        assert settings.wifi.interface == "wlan0"
        assert settings.mtr.max_hops == 30
        assert settings.ebpf.enabled is True
        assert settings.backend.enroll_url.startswith("https://")
        assert settings.backend.bootstrap_token is None
        assert settings.icmp.targets == []
        assert settings.icmp.timeout_s == 2.0
        assert settings.tcp.targets == []
        assert settings.http.verify_tls is True
        assert settings.dns.record_types == ["A"]
        assert settings.max_concurrent_probes == 20
        assert settings.latency.enabled is False
        assert settings.latency.targets == []

    def test_max_concurrent_probes_env_override(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "c")
        monkeypatch.setenv("MAX_CONCURRENT_PROBES", "5")
        s = load_settings()
        assert s.max_concurrent_probes == 5

    def test_cpu_pool_workers_defaults_to_the_derived_count(self):
        # No literal here on purpose: ADR 0012 retired the hard-coded 2 that
        # came from the Raspberry Pi 3B, and the default is now derived from
        # the host. Asserting a number would re-introduce the constant and
        # would fail on any machine whose core count differs from the runner's.
        settings = load_settings(collector_id="c")
        assert settings.cpu_pool_workers == thread_pool.default_worker_count()

    def test_cpu_pool_workers_env_override(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "c")
        monkeypatch.setenv("CPU_POOL_WORKERS", "6")
        s = load_settings()
        assert s.cpu_pool_workers == 6

    def test_cpu_pool_workers_must_be_positive(self):
        with pytest.raises(ConfigError):
            load_settings(collector_id="c", cpu_pool_workers=0)

    @pytest.mark.parametrize("scan_level_max", ["1", "2", "3"])
    def test_scan_level_max_env_var_string_is_coerced(self, monkeypatch, scan_level_max):
        # Found live on lab host .33: env vars are always strings, and
        # pydantic-settings' env source doesn't coerce them for
        # Literal[int, ...] fields — SCAN_LEVEL_MAX=1 arrived as "1" and
        # failed Literal[1, 2, 3] validation outright instead of being
        # treated as int 1.
        monkeypatch.setenv("COLLECTOR_ID", "c")
        monkeypatch.setenv("SCAN_LEVEL_MAX", scan_level_max)
        s = load_settings()
        assert s.scan_level_max == int(scan_level_max)

    def test_scan_level_max_env_var_out_of_range_still_rejected(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "c")
        monkeypatch.setenv("SCAN_LEVEL_MAX", "9")
        with pytest.raises(ConfigError):
            load_settings()

    def test_scan_level_max_env_var_non_numeric_still_rejected(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "c")
        monkeypatch.setenv("SCAN_LEVEL_MAX", "bogus")
        with pytest.raises(ConfigError):
            load_settings()

    def test_max_concurrent_probes_must_be_positive(self):
        with pytest.raises(ConfigError):
            load_settings(collector_id="c", max_concurrent_probes=0)

    def test_missing_required_collector_id_raises_configerror(self):
        with pytest.raises(ConfigError) as exc:
            load_settings()
        assert "collector_id" in str(exc.value)

    def test_invalid_scan_level_rejected(self):
        with pytest.raises(ConfigError):
            load_settings(collector_id="c", scan_level_max=9)

    def test_field_bounds_enforced(self):
        with pytest.raises(ConfigError):
            load_settings(collector_id="c", mtr={"max_hops": 999})

    def test_icmp_targets_accepted(self):
        s = load_settings(
            collector_id="c",
            icmp={
                "targets": [
                    {"target_id": "core-switch", "host": "10.0.0.1"},
                    {"target_id": "upstream-dns", "host": "1.1.1.1"},
                ]
            },
        )
        assert [t.target_id for t in s.icmp.targets] == ["core-switch", "upstream-dns"]
        assert [t.host for t in s.icmp.targets] == ["10.0.0.1", "1.1.1.1"]

    def test_tcp_target_requires_host_and_port(self):
        s = load_settings(
            collector_id="c",
            tcp={"targets": [{"target_id": "web", "host": "10.0.0.1", "port": 443}]},
        )
        assert s.tcp.targets[0].target_id == "web"
        assert s.tcp.targets[0].host == "10.0.0.1"
        assert s.tcp.targets[0].port == 443

    def test_tcp_target_port_out_of_range_rejected(self):
        with pytest.raises(ConfigError):
            load_settings(
                collector_id="c",
                tcp={"targets": [{"target_id": "web", "host": "h", "port": 70000}]},
            )


class TestTargetValidation:
    """S2-02: structured target_id-bearing targets for ICMP/TCP/HTTP/DNS/
    latency, per docs/contracts/METRICS.md's Phase 2 core network families.
    """

    @pytest.mark.parametrize("bad_target_id", ["Core-Switch", "core_switch", "-core", "core-", ""])
    def test_invalid_target_id_rejected(self, bad_target_id):
        with pytest.raises(ConfigError):
            load_settings(
                collector_id="c",
                icmp={"targets": [{"target_id": bad_target_id, "host": "10.0.0.1"}]},
            )

    def test_duplicate_target_id_rejected(self):
        with pytest.raises(ConfigError):
            load_settings(
                collector_id="c",
                icmp={
                    "targets": [
                        {"target_id": "dup", "host": "10.0.0.1"},
                        {"target_id": "dup", "host": "10.0.0.2"},
                    ]
                },
            )

    def test_more_than_32_targets_rejected(self):
        targets = [{"target_id": f"t{i}", "host": "10.0.0.1"} for i in range(33)]
        with pytest.raises(ConfigError):
            load_settings(collector_id="c", icmp={"targets": targets})

    def test_exactly_32_targets_accepted(self):
        targets = [{"target_id": f"t{i}", "host": "10.0.0.1"} for i in range(32)]
        s = load_settings(collector_id="c", icmp={"targets": targets})
        assert len(s.icmp.targets) == 32

    @pytest.mark.parametrize("bad_host", ["", "  ", "host with spaces", "a" * 254])
    def test_invalid_icmp_host_rejected(self, bad_host):
        with pytest.raises(ConfigError):
            load_settings(
                collector_id="c",
                icmp={"targets": [{"target_id": "t", "host": bad_host}]},
            )

    def test_valid_hostname_and_ipv4_accepted(self):
        s = load_settings(
            collector_id="c",
            icmp={
                "targets": [
                    {"target_id": "by-ip", "host": "10.0.0.1"},
                    {"target_id": "by-name", "host": "core.example.com"},
                ]
            },
        )
        assert [t.host for t in s.icmp.targets] == ["10.0.0.1", "core.example.com"]

    @pytest.mark.parametrize("family", ["icmp", "latency"])
    @pytest.mark.parametrize("ipv6", ["::1", "2001:db8::1"])
    def test_ipv6_rejected_for_ipv4_only_probe_families(self, family, ipv6):
        with pytest.raises(ConfigError, match="IPv4 only"):
            load_settings(
                collector_id="c",
                **{family: {"targets": [{"target_id": "v6", "host": ipv6}]}},
            )

    @pytest.mark.parametrize("family", ["icmp", "tcp", "http", "dns", "latency"])
    @pytest.mark.parametrize("bad_timeout", [0.0, -1.0, float("nan"), float("inf"), float("-inf")])
    def test_probe_timeout_must_be_positive_and_finite(self, family, bad_timeout):
        with pytest.raises(ConfigError):
            load_settings(collector_id="c", **{family: {"timeout_s": bad_timeout}})

    @pytest.mark.parametrize("family", ["icmp", "tcp", "http", "dns", "latency"])
    def test_probe_timeout_accepts_positive_finite_value(self, family):
        settings = load_settings(collector_id="c", **{family: {"timeout_s": 0.001}})
        assert getattr(settings, family).timeout_s == 0.001

    @pytest.mark.parametrize("bad_url", ["not-a-url", "ftp://host/path", "http://"])
    def test_invalid_http_url_rejected(self, bad_url):
        with pytest.raises(ConfigError):
            load_settings(
                collector_id="c",
                http={"targets": [{"target_id": "t", "url": bad_url}]},
            )

    def test_valid_http_url_accepted(self):
        s = load_settings(
            collector_id="c",
            http={"targets": [{"target_id": "app", "url": "https://10.0.0.1/health"}]},
        )
        assert s.http.targets[0].url == "https://10.0.0.1/health"

    def test_dns_target_requires_hostname(self):
        s = load_settings(
            collector_id="c",
            dns={"targets": [{"target_id": "app-dns", "hostname": "example.com"}]},
        )
        assert s.dns.targets[0].hostname == "example.com"

    @pytest.mark.parametrize("bad_record_type", ["ANY", "a", "BOGUS"])
    def test_invalid_dns_record_type_rejected(self, bad_record_type):
        with pytest.raises(ConfigError):
            load_settings(collector_id="c", dns={"record_types": [bad_record_type]})

    @pytest.mark.parametrize("record_type", ["A", "AAAA", "CNAME", "MX", "NS", "PTR", "SRV", "TXT"])
    def test_allowed_dns_record_types_accepted(self, record_type):
        s = load_settings(collector_id="c", dns={"record_types": [record_type]})
        assert s.dns.record_types == [record_type]

    def test_latency_disabled_by_default(self):
        s = load_settings(collector_id="c")
        assert s.latency.enabled is False

    def test_latency_target_accepted_when_enabled(self):
        s = load_settings(
            collector_id="c",
            latency={"enabled": True, "targets": [{"target_id": "core", "host": "10.0.0.1"}]},
        )
        assert s.latency.enabled is True
        assert s.latency.targets[0].target_id == "core"


class TestIdentityDnsLabels:
    """ADR 0009: collector_id/site_id are lower-case RFC 1123 DNS labels."""

    @pytest.mark.parametrize(
        "collector_id",
        ["c", "a1", "node-1", "probe-site-a-01", "a" * 63],
    )
    def test_valid_collector_id_accepted(self, collector_id):
        s = load_settings(collector_id=collector_id)
        assert s.collector_id == collector_id

    @pytest.mark.parametrize(
        "site_id",
        ["default", "site-a", "s", "a" * 63],
    )
    def test_valid_site_id_accepted(self, site_id):
        s = load_settings(collector_id="c", site_id=site_id)
        assert s.site_id == site_id

    @pytest.mark.parametrize(
        "collector_id",
        [
            "Node-1",  # uppercase not silently lowercased — must be rejected
            "NODE1",
            "node_1",  # underscore is not a valid DNS-label character
            "-node1",  # cannot start with a hyphen
            "node1-",  # cannot end with a hyphen
            "node 1",  # no whitespace
            "",  # empty
            "a" * 64,  # over the 63-character limit
            "node.1",  # dot is not a DNS-label character (that's a name, not a label)
        ],
    )
    def test_invalid_collector_id_rejected(self, collector_id):
        with pytest.raises(ConfigError) as exc:
            load_settings(collector_id=collector_id)
        assert "collector_id" in str(exc.value)

    def test_invalid_site_id_rejected(self):
        with pytest.raises(ConfigError) as exc:
            load_settings(collector_id="c", site_id="Site-A")
        assert "site_id" in str(exc.value)

    def test_invalid_identity_env_override_rejected(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "c")
        monkeypatch.setenv("SITE_ID", "Bad_Site")
        with pytest.raises(ConfigError):
            load_settings()


class TestEnvLayer:
    def test_scalar_env_override(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "from-env")
        monkeypatch.setenv("SITE_ID", "site-7")
        s = load_settings()
        assert s.collector_id == "from-env"
        assert s.site_id == "site-7"

    def test_nested_env_override(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "c")
        monkeypatch.setenv("WIFI__ENABLED", "false")
        monkeypatch.setenv("BACKEND__URL", "https://other:4317")
        s = load_settings()
        assert s.wifi.enabled is False
        assert s.backend.url == "https://other:4317"

    def test_check_config_env_override(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "c")
        monkeypatch.setenv("ICMP__TIMEOUT_S", "5.0")
        monkeypatch.setenv("HTTP__VERIFY_TLS", "false")
        s = load_settings()
        assert s.icmp.timeout_s == 5.0
        assert s.http.verify_tls is False

    def test_bootstrap_token_env_override(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "c")
        monkeypatch.setenv("BACKEND__BOOTSTRAP_TOKEN", "s3cr3t")
        s = load_settings()
        assert s.backend.bootstrap_token == "s3cr3t"


class TestYamlLayer:
    def _write(self, tmp_path, text):
        p = tmp_path / "collector.yaml"
        p.write_text(text, encoding="utf-8")
        return p

    def test_yaml_file_loaded(self, tmp_path):
        p = self._write(
            tmp_path,
            """
collector_id: yaml-node
site_id: floor-2
scan_level_max: 3
wifi:
  enabled: false
  interface: wlan1
""",
        )
        s = load_settings(p)
        assert s.collector_id == "yaml-node"
        assert s.site_id == "floor-2"
        assert s.scan_level_max == 3
        assert s.wifi.enabled is False
        assert s.wifi.interface == "wlan1"

    def test_yaml_path_via_env_var(self, tmp_path, monkeypatch):
        p = self._write(tmp_path, "collector_id: env-yaml\n")
        monkeypatch.setenv(CONFIG_ENV_VAR, str(p))
        s = load_settings()
        assert s.collector_id == "env-yaml"

    def test_env_overrides_yaml(self, tmp_path, monkeypatch):
        p = self._write(tmp_path, "collector_id: yaml-node\nsite_id: from-yaml\n")
        monkeypatch.setenv("SITE_ID", "from-env")
        s = load_settings(p)
        assert s.collector_id == "yaml-node"  # only in YAML
        assert s.site_id == "from-env"  # env wins over YAML

    def test_init_override_wins_over_all(self, tmp_path, monkeypatch):
        p = self._write(tmp_path, "collector_id: yaml-node\n")
        monkeypatch.setenv("COLLECTOR_ID", "env-node")
        s = load_settings(p, collector_id="explicit")
        assert s.collector_id == "explicit"

    def test_missing_yaml_file_is_ok(self, tmp_path):
        s = load_settings(tmp_path / "nope.yaml", collector_id="c")
        assert s.collector_id == "c"

    def test_bad_yaml_scalar_raises(self, tmp_path):
        p = self._write(tmp_path, "just a bare string, not a mapping")
        with pytest.raises(ConfigError):
            load_settings(p, collector_id="c")

    def test_full_precedence_and_nested_merge(self, tmp_path, monkeypatch):
        path = self._write(tmp_path, "collector_id: yaml-node\nwifi: {interface: wlan9}\n")
        (tmp_path / ".env").write_text(
            "WIFI__ENABLED=true\nSITE_ID=from-dotenv\n", encoding="utf-8"
        )
        monkeypatch.setenv("WIFI__ENABLED", "false")

        settings = load_settings(path, site_id="explicit")
        assert settings.collector_id == "yaml-node"
        assert settings.site_id == "explicit"
        assert settings.wifi.interface == "wlan9"
        assert settings.wifi.enabled is False
        assert settings.wifi.scan_interval_s == 60
        assert load_settings(path).site_id == "from-dotenv"

    @pytest.mark.parametrize("content", [
        "[]", "false", "unrecognized: true", "wifi: {enabledd: true}",
        "host: {cpu: true, cpu: false}", "site_id: \x00", "scan_level_max: !!int invalid",
    ])
    def test_reload_rejects_malformed_or_unknown_yaml(self, tmp_path, content):
        path = self._write(tmp_path, content)
        with pytest.raises(ConfigError):
            load_settings(path, require_config_file=True, collector_id="c")

    def test_reload_rejects_a_missing_yaml_file(self, tmp_path):
        with pytest.raises(ConfigError, match="disappeared"):
            load_settings(tmp_path / "missing.yaml", require_config_file=True, collector_id="c")

    def test_error_does_not_repeat_input_or_include_chained_exception(self, tmp_path, monkeypatch):
        token = "fixture-value-for-redaction"
        monkeypatch.setenv("HTTP__TARGETS", f"[{token}]")
        path = self._write(tmp_path, "collector_id: yaml-node\n")
        with pytest.raises(ConfigError) as invalid_env:
            load_settings(path)
        monkeypatch.delenv("HTTP__TARGETS")
        path.write_text(f"backend: {{bootstrap_token: [{token}]}}", encoding="utf-8")
        with pytest.raises(ConfigError) as invalid_value:
            load_settings(path, collector_id="c")
        path.write_text(f"backend: {{bootstrap_token: [{token}]", encoding="utf-8")
        with pytest.raises(ConfigError) as invalid_yaml:
            load_settings(path, collector_id="c")

        for result in (invalid_env, invalid_value, invalid_yaml):
            assert token not in str(result.value)
            assert result.value.__suppress_context__

    def test_yaml_path_not_leaked_after_load(self, tmp_path):
        # After a load with a YAML file, a later default load must not still
        # see it (module-level path must be reset).
        p = self._write(tmp_path, "collector_id: yaml-node\n")
        load_settings(p)
        with pytest.raises(ConfigError):
            load_settings()  # no collector_id anywhere now


class TestSighup:
    @pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="POSIX only")
    async def test_sighup_installs_and_removes_handler(self):
        event = asyncio.Event()
        remove_handler = install_sighup_reload(event.set)
        assert remove_handler is not None
        remove_handler()

    @pytest.mark.skipif(hasattr(signal, "SIGHUP"), reason="non-POSIX only")
    async def test_sighup_noop_without_signal(self):
        assert install_sighup_reload(lambda: None) is None


def test_settings_is_basesettings():
    assert issubclass(CollectorSettings, __import__("pydantic_settings").BaseSettings)


class TestSpoolConfig:
    """#32: the durable export spool's bounds."""

    def test_defaults_match_the_contract(self):
        s = load_settings(collector_id="c1")
        assert s.spool.enabled is True
        assert s.spool.max_age_s == SPOOL_MAX_AGE_S == 86_400
        assert s.spool.max_bytes == SPOOL_MAX_BYTES == 200 * 1024 * 1024

    def test_default_path_is_under_data_dir(self, tmp_path):
        s = load_settings(collector_id="c1", data_dir=str(tmp_path))
        assert s.spool_path() == str(tmp_path / "spool" / "metrics.sqlite3")

    def test_explicit_path_wins(self, tmp_path):
        path = str(tmp_path / "elsewhere.sqlite3")
        s = load_settings(collector_id="c1", spool={"path": path})
        assert s.spool_path() == path

    def test_event_and_metric_spool_path_cannot_overlap(self, tmp_path):
        with pytest.raises(ConfigError, match="event and metric spool paths must differ"):
            load_settings(
                collector_id="c1",
                data_dir=str(tmp_path),
                events_enabled=True,
                spool={"path": str(tmp_path / "spool" / "events.sqlite3")},
            )

    @pytest.mark.parametrize(
        "override",
        [
            {"max_age_s": 86_401},
            {"max_bytes": 200 * 1024 * 1024 + 1},
            {"max_bytes": 0},
            {"batch_size": 0},
            {"max_attempts": 0},
        ],
    )
    def test_out_of_bounds_values_are_rejected(self, override):
        with pytest.raises(ConfigError):
            load_settings(collector_id="c1", spool=override)

    def test_env_vars_configure_the_spool(self, monkeypatch):
        monkeypatch.setenv("COLLECTOR_ID", "c1")
        monkeypatch.setenv("SPOOL__ENABLED", "false")
        monkeypatch.setenv("SPOOL__MAX_AGE_S", "3600")
        s = load_settings()
        assert s.spool.enabled is False
        assert s.spool.max_age_s == 3600


class TestHotBufferConfig:
    """#35: the recent-sample window's bounds."""

    def test_defaults(self, tmp_path):
        s = load_settings(collector_id="c1", data_dir=str(tmp_path))
        assert s.hot.enabled is True
        assert s.hot.window_s == 1800
        assert s.hot_path() == str(tmp_path / "hot.lmdb")

    @pytest.mark.parametrize(
        "override",
        [{"window_s": 3601}, {"map_size_bytes": 1000}, {"map_size_bytes": 300 * 1024 * 1024},
         {"max_records": 0}],
    )
    def test_out_of_bounds_values_are_rejected(self, override):
        with pytest.raises(ConfigError):
            load_settings(collector_id="c1", hot=override)
