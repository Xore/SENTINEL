package metricquery

import (
	"net/url"
	"testing"
	"time"
)

func validValues(now time.Time) url.Values {
	return url.Values{
		"metric":       {"sentinel_collector_heartbeat_total"},
		"site_id":      {"site-a"},
		"collector_id": {"dev-node-1"},
		"start":        {now.Add(-time.Hour).Format(time.RFC3339)},
		"end":          {now.Format(time.RFC3339)},
		"step":         {"30"},
	}
}

func TestParseAcceptsBoundedCatalogQuery(t *testing.T) {
	now := time.Now().UTC().Truncate(time.Second)
	query, err := Parse(validValues(now), now)
	if err != nil {
		t.Fatal(err)
	}
	if query.SiteID != "site-a" || query.CollectorID != "dev-node-1" ||
		query.Step != 30*time.Second {
		t.Fatalf("unexpected query: %+v", query)
	}
}

func TestParseAcceptsCanonicalProbeMetricsAndHistogramProjections(t *testing.T) {
	now := time.Now().UTC().Truncate(time.Second)
	metrics := []string{
		"sentinel_collector_icmp_rtt_seconds",
		"sentinel_collector_icmp_rtt_seconds_bucket",
		"sentinel_collector_icmp_loss_ratio",
		"sentinel_collector_tcp_connect_seconds_sum",
		"sentinel_collector_http_response_seconds_count",
		"sentinel_collector_dns_resolve_seconds_bucket",
		"sentinel_collector_latency_rtt_seconds",
		"sentinel_collector_latency_jitter_seconds",
		"sentinel_collector_latency_loss_ratio",
		"sentinel_collector_host_cpu_utilization_ratio",
		"sentinel_collector_host_memory_used_ratio",
		"sentinel_collector_host_load1",
		"sentinel_collector_host_load5",
		"sentinel_collector_host_load15",
		"sentinel_collector_host_disk_used_ratio",
		"sentinel_collector_host_network_receive_bytes_per_second",
		"sentinel_collector_host_network_transmit_bytes_per_second",
		"sentinel_collector_host_process_running",
		"sentinel_collector_host_service_active",
		"sentinel_collector_wifi_connected",
		"sentinel_collector_wifi_signal_dbm",
		"sentinel_collector_wifi_signal_quality_ratio",
		"sentinel_collector_wifi_receive_bitrate_bytes_per_second",
		"sentinel_collector_wifi_transmit_bitrate_bytes_per_second",
		"sentinel_collector_wifi_ap_changes_total",
		"sentinel_collector_mtr_hop_rtt_seconds",
		"sentinel_collector_mtr_hop_loss_ratio",
		"sentinel_collector_mtr_destination_reached",
		"sentinel_collector_mtr_hop_count",
		"sentinel_collector_mtr_path_changes_total",
		"sentinel_collector_spool_records",
		"sentinel_collector_spool_bytes",
		"sentinel_collector_spool_oldest_age_seconds",
		"sentinel_collector_spool_quarantined_records",
		"sentinel_collector_spool_enqueued_total",
		"sentinel_collector_spool_replayed_total",
		"sentinel_collector_spool_replay_failures_total",
		"sentinel_collector_spool_dropped_total",
		"sentinel_collector_hot_buffer_records",
		"sentinel_collector_hot_buffer_bytes",
		"sentinel_collector_health_score",
		"sentinel_collector_health_component_score",
		"sentinel_collector_certificate_expiry_seconds",
	}
	for _, metric := range metrics {
		t.Run(metric, func(t *testing.T) {
			values := validValues(now)
			values.Set("metric", metric)
			query, err := Parse(values, now)
			if err != nil {
				t.Fatal(err)
			}
			if query.Metric != metric {
				t.Fatalf("metric = %q, want %q", query.Metric, metric)
			}
		})
	}
}

func TestParseRejectsUnsafeInputs(t *testing.T) {
	now := time.Now().UTC().Truncate(time.Second)
	tests := map[string]func(url.Values){
		"arbitrary MetricsQL": func(values url.Values) {
			values.Set("metric", `rate(http_requests_total[5m])`)
		},
		"unknown metric": func(values url.Values) {
			values.Set("metric", "process_cpu_seconds_total")
		},
		"invalid site": func(values url.Values) {
			values.Set("site_id", `site-a"} or {site_id="site-b`)
		},
		"range too large": func(values url.Values) {
			values.Set("start", now.Add(-25*time.Hour).Format(time.RFC3339))
		},
		"too many points": func(values url.Values) {
			values.Set("start", now.Add(-24*time.Hour).Format(time.RFC3339))
			values.Set("step", "10")
		},
		"future end": func(values url.Values) {
			values.Set("end", now.Add(6*time.Minute).Format(time.RFC3339))
		},
		"overflow step": func(values url.Values) {
			values.Set("step", "9223372036854775807")
		},
		"duplicate": func(values url.Values) {
			values["site_id"] = []string{"site-a", "site-b"}
		},
		"unknown parameter": func(values url.Values) {
			values.Set("query", "up")
		},
	}
	for name, mutate := range tests {
		t.Run(name, func(t *testing.T) {
			values := validValues(now)
			mutate(values)
			if _, err := Parse(values, now); err == nil {
				t.Fatal("Parse() succeeded, want rejection")
			}
		})
	}
}
