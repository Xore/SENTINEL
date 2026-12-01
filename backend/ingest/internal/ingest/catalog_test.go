package ingest

import (
	"encoding/json"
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

// TestCatalogRequiredResourceAttributesMatchIngestEnforcement checks, for every
// required resource attribute in the catalog, that validateRequest rejects a
// request without it exactly when the catalog says ingest enforces it. A
// required attribute the catalog marks ingest_enforced=false is a documented gap
// and must still be accepted, so the gap cannot close or widen silently.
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
