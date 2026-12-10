package ingest

import (
	"bytes"
	"encoding/json"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"os"
	"path/filepath"
	"testing"

	"github.com/Xore/analyseLaptop/backend/ingest/internal/identity"
	collectormetricspb "go.opentelemetry.io/proto/otlp/collector/metrics/v1"
	commonpb "go.opentelemetry.io/proto/otlp/common/v1"
	metricspb "go.opentelemetry.io/proto/otlp/metrics/v1"
	resourcepb "go.opentelemetry.io/proto/otlp/resource/v1"
)

// catalogResourceAttribute mirrors one entry of resource_attributes in
// contracts/metrics/catalog-v1.json.
type catalogResourceAttribute struct {
	OTLPKey        string   `json:"otlp_key"`
	Required       bool     `json:"required"`
	IngestEnforced bool     `json:"ingest_enforced"`
	Values         []string `json:"values"`
	LegacyValues   []string `json:"legacy_values"`
}

type catalogResourceFile struct {
	ResourceAttributes []catalogResourceAttribute `json:"resource_attributes"`
}

var catalogIdentity = identity.Collector{SiteID: "site-a", CollectorID: "node-1"}

func loadResourceAttributes(t *testing.T) []catalogResourceAttribute {
	t.Helper()
	path := filepath.Join("..", "..", "..", "..", "contracts", "metrics", "catalog-v1.json")
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read metric catalog: %v", err)
	}
	var catalog catalogResourceFile
	if err := json.Unmarshal(data, &catalog); err != nil {
		t.Fatalf("parse metric catalog: %v", err)
	}
	if len(catalog.ResourceAttributes) == 0 {
		t.Fatal("catalog lists no resource attributes")
	}
	return catalog.ResourceAttributes
}

// sampleResourceValue is a value the catalog accepts for the attribute. Identity
// attributes must match catalogIdentity; the others take the first listed value.
func sampleResourceValue(t *testing.T, attribute catalogResourceAttribute) string {
	t.Helper()
	switch attribute.OTLPKey {
	case attributeSiteID:
		return catalogIdentity.SiteID
	case attributeCollectorID:
		return catalogIdentity.CollectorID
	}
	if len(attribute.Values) > 0 {
		return attribute.Values[0]
	}
	if attribute.OTLPKey == "service.version" {
		return "2.0.0"
	}
	t.Fatalf("no sample value for catalog resource attribute %q", attribute.OTLPKey)
	return ""
}

// catalogRequest carries every catalog resource attribute except omit, with
// overrides applied. It is a single ResourceMetrics, as a collector sends it.
func catalogRequest(
	t *testing.T,
	attributes []catalogResourceAttribute,
	omit string,
	overrides map[string]string,
) *collectormetricspb.ExportMetricsServiceRequest {
	t.Helper()
	var keyValues []*commonpb.KeyValue
	for _, attribute := range attributes {
		if attribute.OTLPKey == omit {
			continue
		}
		value := sampleResourceValue(t, attribute)
		if override, ok := overrides[attribute.OTLPKey]; ok {
			value = override
		}
		keyValues = append(keyValues, stringAttribute(attribute.OTLPKey, value))
	}
	return &collectormetricspb.ExportMetricsServiceRequest{
		ResourceMetrics: []*metricspb.ResourceMetrics{{
			Resource: &resourcepb.Resource{Attributes: keyValues},
		}},
	}
}

func TestCatalogRequiredResourceAttributesMatchIngestEnforcement(t *testing.T) {
	attributes := loadResourceAttributes(t)

	if err := validateRequest(catalogRequest(t, attributes, "", nil), catalogIdentity); err != nil {
		t.Fatalf("a complete catalog request is rejected: %v", err)
	}
	for _, attribute := range attributes {
		if !attribute.Required {
			continue
		}
		t.Run("without "+attribute.OTLPKey, func(t *testing.T) {
			err := validateRequest(catalogRequest(t, attributes, attribute.OTLPKey, nil), catalogIdentity)
			if attribute.IngestEnforced && err == nil {
				t.Fatalf("catalog says ingest enforces %s, but a request without it is accepted",
					attribute.OTLPKey)
			}
			if !attribute.IngestEnforced && err != nil {
				t.Fatalf("catalog says ingest does not enforce %s, but a request without it is rejected: %v",
					attribute.OTLPKey, err)
			}
		})
	}
}

// TestCatalogResourceAttributeValuesMatchIngest checks the bounded values for
// enforced attributes: every accepted and legacy value passes, and an unlisted
// value is rejected.
func TestCatalogResourceAttributeValuesMatchIngest(t *testing.T) {
	attributes := loadResourceAttributes(t)
	for _, attribute := range attributes {
		if !attribute.IngestEnforced || len(attribute.Values) == 0 {
			continue
		}
		accepted := append(append([]string{}, attribute.Values...), attribute.LegacyValues...)
		for _, value := range accepted {
			err := validateRequest(
				catalogRequest(t, attributes, "", map[string]string{attribute.OTLPKey: value}),
				catalogIdentity,
			)
			if err != nil {
				t.Errorf("%s=%q is listed in the catalog but rejected: %v", attribute.OTLPKey, value, err)
			}
		}
		err := validateRequest(
			catalogRequest(t, attributes, "", map[string]string{attribute.OTLPKey: "unlisted-value"}),
			catalogIdentity,
		)
		if err == nil {
			t.Errorf("%s=unlisted-value is accepted, but the catalog does not list it", attribute.OTLPKey)
		}
	}
}

func TestEmbeddedCatalog(t *testing.T) {
	source, err := os.ReadFile("../../../../contracts/metrics/catalog-v1.json")
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(source, catalogJSON) {
		t.Fatal("embedded catalog differs; run go generate ./internal/ingest")
	}
}

func TestResourceValidationPrecedesRegistryAndSink(t *testing.T) {
	for name, attr := range map[string]*commonpb.KeyValue{
		"forbidden": stringAttribute("host", "secret"),
		"unknown":   stringAttribute("client_tag", "random"),
		"duplicate": stringAttribute("collector_id", "node-1"),
	} {
		t.Run(name, func(t *testing.T) {
			req := request("site-a", "node-1", "sentinel-collector")
			res := req.ResourceMetrics[0].Resource
			res.Attributes = append(res.Attributes, attr)
			registry, sink := &recordingRegistry{}, &recordingSink{}
			service, _ := NewService(sink, registry)
			_, err := service.Export(collectorContext(t, "site-a", "node-1"), req)
			if status.Code(err) != codes.InvalidArgument || registry.calls != 0 || sink.calls != 0 {
				t.Fatalf("code=%v registry=%d sink=%d", status.Code(err), registry.calls, sink.calls)
			}
		})
	}
}

func TestCollectorVersion(t *testing.T) {
	attributes := loadResourceAttributes(t)
	for _, v := range []string{"", "dev", "01.0.0", "1.2.3-01", "1.0.0 garbage"} {
		if validateRequest(catalogRequest(t, attributes, "", map[string]string{"service.version": v}), catalogIdentity) == nil {
			t.Errorf("accepted version %q", v)
		}
	}
	for _, v := range []string{"1.0.0", "2.0.0-dev", "1.2.3-rc.1+build.03"} {
		if err := validateRequest(catalogRequest(t, attributes, "", map[string]string{"service.version": v}), catalogIdentity); err != nil {
			t.Errorf("version %q: %v", v, err)
		}
	}
}

func TestMetricLabelPolicy(t *testing.T) {
	check := stringAttribute("check", "heartbeat")
	outcome := stringAttribute("outcome", "ok")
	reason := stringAttribute("reason", "spooled")
	for _, tt := range []struct {
		name, family string
		attrs        []*commonpb.KeyValue
		valid        bool
	}{
		{"valid", "check_runs_total", []*commonpb.KeyValue{check, outcome}, true},
		{"forbidden", "heartbeat_total", []*commonpb.KeyValue{stringAttribute("request_id", "secret")}, false},
		{"unexpected", "heartbeat_total", []*commonpb.KeyValue{check}, false},
		{"unknown family", "not_in_catalog", nil, false},
		{"missing", "check_runs_total", []*commonpb.KeyValue{outcome}, false},
		{"duplicate", "check_runs_total", []*commonpb.KeyValue{check, check, outcome}, false},
		{"enum", "check_runs_total", []*commonpb.KeyValue{check, stringAttribute("outcome", "error text")}, false},
		{"family enum", "export_failures_total", []*commonpb.KeyValue{reason}, true},
		{"other family enum", "spool_dropped_total", []*commonpb.KeyValue{reason}, false},
		{"identifier", "icmp_rtt_seconds", []*commonpb.KeyValue{stringAttribute("target_id", "https://host")}, false},
		{"wrong type", "icmp_rtt_seconds", []*commonpb.KeyValue{{Key: "target_id", Value: &commonpb.AnyValue{Value: &commonpb.AnyValue_IntValue{IntValue: 2}}}}, false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			metric := &metricspb.Metric{Name: "sentinel_collector_" + tt.family, Data: &metricspb.Metric_Sum{Sum: &metricspb.Sum{DataPoints: []*metricspb.NumberDataPoint{{Attributes: tt.attrs}}}}}
			if err := metricCatalog.validateMetric(metric, make(batchCounts)); (err == nil) != tt.valid {
				t.Fatalf("valid=%t error=%v", tt.valid, err)
			}
		})
	}
}

func TestRepeatedMetricMessagesShareValueBudget(t *testing.T) {
	req := request("site-a", "node-1", "sentinel-collector")
	add := func(iface string) {
		point := &metricspb.NumberDataPoint{Attributes: []*commonpb.KeyValue{stringAttribute("interface", iface)}}
		metric := &metricspb.Metric{Name: "sentinel_collector_wifi_connected", Data: &metricspb.Metric_Gauge{Gauge: &metricspb.Gauge{DataPoints: []*metricspb.NumberDataPoint{point}}}}
		res := req.ResourceMetrics[0]
		res.ScopeMetrics = append(res.ScopeMetrics, &metricspb.ScopeMetrics{Metrics: []*metricspb.Metric{metric}})
	}
	add("wlan0")
	add("wlan0")
	if err := validateRequest(req, catalogIdentity); err != nil {
		t.Fatal(err)
	}
	add("wlan1")
	if validateRequest(req, catalogIdentity) == nil {
		t.Fatal("accepted a second interface for a single-interface metric")
	}
}

func TestAllOTLPPointTypesRejectForbiddenAttributes(t *testing.T) {
	attrs := []*commonpb.KeyValue{stringAttribute("ssid", "sensitive")}
	number := &metricspb.NumberDataPoint{Attributes: attrs}
	metrics := []*metricspb.Metric{
		{Data: &metricspb.Metric_Gauge{Gauge: &metricspb.Gauge{DataPoints: []*metricspb.NumberDataPoint{number}}}},
		{Data: &metricspb.Metric_Sum{Sum: &metricspb.Sum{DataPoints: []*metricspb.NumberDataPoint{number}}}},
		{Data: &metricspb.Metric_Histogram{Histogram: &metricspb.Histogram{DataPoints: []*metricspb.HistogramDataPoint{{Attributes: attrs}}}}},
		{Data: &metricspb.Metric_ExponentialHistogram{ExponentialHistogram: &metricspb.ExponentialHistogram{DataPoints: []*metricspb.ExponentialHistogramDataPoint{{Attributes: attrs}}}}},
		{Data: &metricspb.Metric_Summary{Summary: &metricspb.Summary{DataPoints: []*metricspb.SummaryDataPoint{{Attributes: attrs}}}}},
	}
	for _, m := range metrics {
		m.Name = "sentinel_collector_heartbeat_total"
		if metricCatalog.validateMetric(m, make(batchCounts)) == nil {
			t.Errorf("accepted forbidden attributes on %T", m.Data)
		}
	}
}

func TestLegacyAliasAndNestedAttributes(t *testing.T) {
	point := &metricspb.NumberDataPoint{}
	metric := &metricspb.Metric{Name: "collector_heartbeat_total", Data: &metricspb.Metric_Sum{Sum: &metricspb.Sum{DataPoints: []*metricspb.NumberDataPoint{point}}}}
	scope := &metricspb.ScopeMetrics{Metrics: []*metricspb.Metric{metric}}
	req := request("site-a", "node-1", "analyselaptop-collector")
	req.ResourceMetrics[0].ScopeMetrics = []*metricspb.ScopeMetrics{scope}
	if err := validateRequest(req, catalogIdentity); err != nil {
		t.Fatal(err)
	}
	attrs := []*commonpb.KeyValue{stringAttribute("user_id", "private")}
	scope.Scope = &commonpb.InstrumentationScope{Attributes: attrs}
	if validateRequest(req, catalogIdentity) == nil {
		t.Fatal("accepted scope attributes")
	}
	scope.Scope = nil
	metric.Metadata = attrs
	if validateRequest(req, catalogIdentity) == nil {
		t.Fatal("accepted metric metadata attributes")
	}
	metric.Metadata = nil
	point.Exemplars = []*metricspb.Exemplar{{FilteredAttributes: attrs}}
	if validateRequest(req, catalogIdentity) == nil {
		t.Fatal("accepted exemplar filtered attributes")
	}
}
