package metricquery

import (
	"errors"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"time"
)

const (
	maxRange       = 24 * time.Hour
	minStep        = 10 * time.Second
	maxStep        = time.Hour
	maxPoints      = 2_000
	maxFutureClock = 5 * time.Minute
)

var identifierPattern = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)

// QueryableMetrics returns the canonical metric names accepted by Parse, sorted.
// Contract tests compare it with the metric enumeration in the OpenAPI document.
func QueryableMetrics() []string {
	names := make([]string, 0, len(metricCatalog))
	for name := range metricCatalog {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

var metricCatalog = map[string]struct{}{
	"sentinel_collector_heartbeat_total":                        {},
	"sentinel_collector_check_runs_total":                       {},
	"sentinel_collector_check_duration_seconds":                 {},
	"sentinel_collector_check_duration_seconds_bucket":          {},
	"sentinel_collector_check_duration_seconds_count":           {},
	"sentinel_collector_check_duration_seconds_sum":             {},
	"sentinel_collector_export_failures_total":                  {},
	"sentinel_collector_cycle_duration_seconds":                 {},
	"sentinel_collector_cycle_duration_seconds_bucket":          {},
	"sentinel_collector_cycle_duration_seconds_count":           {},
	"sentinel_collector_cycle_duration_seconds_sum":             {},
	"sentinel_collector_event_loop_lag_seconds":                 {},
	"sentinel_collector_icmp_rtt_seconds":                       {},
	"sentinel_collector_icmp_rtt_seconds_bucket":                {},
	"sentinel_collector_icmp_rtt_seconds_count":                 {},
	"sentinel_collector_icmp_rtt_seconds_sum":                   {},
	"sentinel_collector_icmp_loss_ratio":                        {},
	"sentinel_collector_tcp_connect_seconds":                    {},
	"sentinel_collector_tcp_connect_seconds_bucket":             {},
	"sentinel_collector_tcp_connect_seconds_count":              {},
	"sentinel_collector_tcp_connect_seconds_sum":                {},
	"sentinel_collector_http_response_seconds":                  {},
	"sentinel_collector_http_response_seconds_bucket":           {},
	"sentinel_collector_http_response_seconds_count":            {},
	"sentinel_collector_http_response_seconds_sum":              {},
	"sentinel_collector_dns_resolve_seconds":                    {},
	"sentinel_collector_dns_resolve_seconds_bucket":             {},
	"sentinel_collector_dns_resolve_seconds_count":              {},
	"sentinel_collector_dns_resolve_seconds_sum":                {},
	"sentinel_collector_latency_rtt_seconds":                    {},
	"sentinel_collector_latency_jitter_seconds":                 {},
	"sentinel_collector_latency_loss_ratio":                     {},
	"sentinel_collector_host_cpu_utilization_ratio":             {},
	"sentinel_collector_host_memory_used_ratio":                 {},
	"sentinel_collector_host_load1":                             {},
	"sentinel_collector_host_load5":                             {},
	"sentinel_collector_host_load15":                            {},
	"sentinel_collector_host_disk_used_ratio":                   {},
	"sentinel_collector_host_network_receive_bytes_per_second":  {},
	"sentinel_collector_host_network_transmit_bytes_per_second": {},
	"sentinel_collector_host_process_running":                   {},
	"sentinel_collector_host_service_active":                    {},
	"sentinel_collector_wifi_connected":                         {},
	"sentinel_collector_wifi_signal_dbm":                        {},
	"sentinel_collector_wifi_signal_quality_ratio":              {},
	"sentinel_collector_wifi_receive_bitrate_bytes_per_second":  {},
	"sentinel_collector_wifi_transmit_bitrate_bytes_per_second": {},
	"sentinel_collector_wifi_ap_changes_total":                  {},
	"sentinel_collector_mtr_hop_rtt_seconds":                    {},
	"sentinel_collector_mtr_hop_loss_ratio":                     {},
	"sentinel_collector_mtr_destination_reached":                {},
	"sentinel_collector_mtr_hop_count":                          {},
	"sentinel_collector_mtr_path_changes_total":                 {},
	"sentinel_collector_spool_records":                          {},
	"sentinel_collector_spool_bytes":                            {},
	"sentinel_collector_spool_oldest_age_seconds":               {},
	"sentinel_collector_spool_quarantined_records":              {},
	"sentinel_collector_spool_enqueued_total":                   {},
	"sentinel_collector_spool_replayed_total":                   {},
	"sentinel_collector_spool_replay_failures_total":            {},
	"sentinel_collector_spool_dropped_total":                    {},
	"sentinel_collector_hot_buffer_records":                     {},
	"sentinel_collector_hot_buffer_bytes":                       {},
	"sentinel_collector_health_score":                           {},
	"sentinel_collector_health_component_score":                 {},
	"sentinel_collector_certificate_expiry_seconds":             {},
}

// Parse validates an API query without accepting arbitrary MetricsQL text.
func Parse(values url.Values, now time.Time) (Query, error) {
	if len(values) > 6 {
		return Query{}, errors.New("unknown query parameter")
	}
	for key := range values {
		switch key {
		case "metric", "site_id", "collector_id", "start", "end", "step":
		default:
			return Query{}, errors.New("unknown query parameter")
		}
		if len(values[key]) != 1 {
			return Query{}, errors.New("duplicate query parameter")
		}
	}

	metric := values.Get("metric")
	if _, ok := metricCatalog[metric]; !ok {
		return Query{}, errors.New("metric is not queryable")
	}
	siteID := values.Get("site_id")
	collectorID := values.Get("collector_id")
	if !identifierPattern.MatchString(siteID) ||
		(collectorID != "" && !identifierPattern.MatchString(collectorID)) {
		return Query{}, errors.New("invalid identifier")
	}
	start, err := time.Parse(time.RFC3339, values.Get("start"))
	if err != nil {
		return Query{}, errors.New("invalid start")
	}
	end, err := time.Parse(time.RFC3339, values.Get("end"))
	if err != nil {
		return Query{}, errors.New("invalid end")
	}
	stepSeconds, err := strconv.ParseInt(values.Get("step"), 10, 64)
	if err != nil || stepSeconds < int64(minStep/time.Second) ||
		stepSeconds > int64(maxStep/time.Second) {
		return Query{}, errors.New("invalid step")
	}
	step := time.Duration(stepSeconds) * time.Second
	span := end.Sub(start)
	if span <= 0 || span > maxRange || end.After(now.Add(maxFutureClock)) {
		return Query{}, errors.New("invalid range")
	}
	if span/step+1 > maxPoints {
		return Query{}, errors.New("invalid step")
	}
	return Query{
		Metric:      metric,
		SiteID:      siteID,
		CollectorID: collectorID,
		Start:       start,
		End:         end,
		Step:        step,
	}, nil
}
