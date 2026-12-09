package envelope

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// identifierFixtureDir is relative to this package: backend/ingest/internal/envelope.
const identifierFixtureDir = contractDir + "/fixtures/identifiers"

// identifierFixture mirrors docs/contracts/fixtures/identifiers/<name>.json.
type identifierFixture struct {
	Identifier string   `json:"identifier"`
	Valid      []string `json:"valid"`
	Invalid    []string `json:"invalid"`
}

func loadIdentifierFixture(t *testing.T, name string) identifierFixture {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(identifierFixtureDir, name+".json"))
	if err != nil {
		t.Fatal(err)
	}
	var fixture identifierFixture
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatalf("decode %s fixture: %v", name, err)
	}
	return fixture
}

// baseEnvelope is a schema-valid envelope from the shared event fixtures. Each
// identifier case is substituted into it and sent through the real Decode, so
// the decoder must accept exactly the values the shared fixtures call valid.
func baseEnvelope(t *testing.T) map[string]any {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(contractDir, "fixtures", "event-envelope", "valid", "py-heartbeat-no-optional-fields.json"))
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]any
	if err := json.Unmarshal(raw, &fields); err != nil {
		t.Fatal(err)
	}
	return fields
}

func decodeWith(t *testing.T, base map[string]any, field, value string) error {
	t.Helper()
	fields := make(map[string]any, len(base)+2)
	for k, v := range base {
		fields[k] = v
	}
	fields[field] = value
	if field == "event_id" {
		// schema_version 1 requires idempotency_key == event_id.
		fields["idempotency_key"] = value
	}
	data, err := json.Marshal(fields)
	if err != nil {
		t.Fatal(err)
	}
	_, err = Decode(data)
	return err
}

// The ingest decoder checks event_id, correlation_id and the site, collector
// and tenant identifiers. It must agree with the shared identifier fixtures.
func TestDecoderAgreesWithSharedIdentifierFixtures(t *testing.T) {
	base := baseEnvelope(t)
	uuid := loadIdentifierFixture(t, "uuid")
	dnsLabel := loadIdentifierFixture(t, "dns_label")

	cases := []struct {
		field   string
		fixture identifierFixture
	}{
		{"event_id", uuid},
		{"correlation_id", uuid},
		{"site_id", dnsLabel},
		{"collector_id", dnsLabel},
		{"tenant_id", dnsLabel},
	}
	for _, tc := range cases {
		t.Run(tc.field, func(t *testing.T) {
			for _, value := range tc.fixture.Valid {
				if err := decodeWith(t, base, tc.field, value); err != nil {
					t.Errorf("decoder rejected valid %q: %v", value, err)
				}
			}
			for _, value := range tc.fixture.Invalid {
				if err := decodeWith(t, base, tc.field, value); err == nil {
					t.Errorf("decoder accepted invalid %q", value)
				}
			}
		})
	}
}
