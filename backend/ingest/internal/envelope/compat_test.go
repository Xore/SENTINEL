package envelope

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/santhosh-tekuri/jsonschema/v6"
)

// contractDir is relative to this package: backend/ingest/internal/envelope.
const contractDir = "../../../../docs/contracts"

// Shared fixtures: the Python producer (collector/events/envelope.py) generates
// the valid/ files and the invalid/ files are generated from the same contract,
// so both languages must agree on every one of them.
const fixtureDir = contractDir + "/fixtures/event-envelope"

func loadSchema(t *testing.T) *jsonschema.Schema {
	t.Helper()
	path, err := filepath.Abs(filepath.Join(contractDir, "event-envelope.schema.json"))
	if err != nil {
		t.Fatal(err)
	}
	compiler := jsonschema.NewCompiler()
	compiler.DefaultDraft(jsonschema.Draft2020)
	compiler.AssertFormat()
	schema, err := compiler.Compile(path)
	if err != nil {
		t.Fatalf("compile %s: %v", path, err)
	}
	return schema
}

func fixtureFiles(t *testing.T, kind string) []string {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(fixtureDir, kind, "*.json"))
	if err != nil {
		t.Fatal(err)
	}
	if len(files) == 0 {
		t.Fatalf("no %s fixtures under %s", kind, fixtureDir)
	}
	sort.Strings(files)
	return files
}

func readFixture(t *testing.T, path string) []byte {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func schemaVerdict(t *testing.T, schema *jsonschema.Schema, data []byte) error {
	t.Helper()
	instance, err := jsonschema.UnmarshalJSON(bytes.NewReader(data))
	if err != nil {
		t.Fatalf("fixture is not JSON: %v", err)
	}
	return schema.Validate(instance)
}

func TestValidFixturesSatisfySchemaAndDecode(t *testing.T) {
	schema := loadSchema(t)
	pythonProduced := 0
	for _, path := range fixtureFiles(t, "valid") {
		name := filepath.Base(path)
		if strings.HasPrefix(name, "py-") {
			pythonProduced++
		}
		t.Run(name, func(t *testing.T) {
			data := readFixture(t, path)
			if err := schemaVerdict(t, schema, data); err != nil {
				t.Fatalf("schema rejects a valid fixture: %v", err)
			}
			if _, err := Decode(data); err != nil {
				t.Fatalf("Decode rejects a valid fixture: %v", err)
			}
		})
	}
	if pythonProduced == 0 {
		t.Fatal("expected Python-produced valid fixtures (py-*.json)")
	}
}

func TestInvalidFixturesAreRejectedBySchemaAndDecode(t *testing.T) {
	schema := loadSchema(t)
	for _, path := range fixtureFiles(t, "invalid") {
		t.Run(filepath.Base(path), func(t *testing.T) {
			data := readFixture(t, path)
			if err := schemaVerdict(t, schema, data); err == nil {
				t.Fatal("schema accepts an invalid fixture")
			}
			env, err := Decode(data)
			if !errors.Is(err, ErrInvalid) {
				t.Fatalf("Decode accepted an invalid fixture: err=%v env=%+v", err, env)
			}
		})
	}
}

// TestAnomalyFixtureFieldsAndCanonicalPayload pins what the Python producer wrote
// (field values, UTC parsing, and the RFC 8785 bytes that content_sha256 covers).
func TestAnomalyFixtureFieldsAndCanonicalPayload(t *testing.T) {
	data := readFixture(t, filepath.Join(fixtureDir, "valid", "py-anomaly-detected.json"))
	env, err := Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	if env.EventID != "5b7e2f1a-9c3d-4e8f-a1b2-c3d4e5f6a7b8" || env.IdempotencyKey != env.EventID {
		t.Fatalf("event identity: %q / %q", env.EventID, env.IdempotencyKey)
	}
	if env.SiteID != "site-a" || env.CollectorID != "collector-01" || env.TenantID != "tenant-acme" {
		t.Fatalf("identity fields: site=%q collector=%q tenant=%q", env.SiteID, env.CollectorID, env.TenantID)
	}
	if want := time.Date(2026, 11, 30, 23, 59, 59, 500000000, time.UTC); !env.OccurredAt.Equal(want) {
		t.Fatalf("occurred_at = %s, want %s", env.OccurredAt, want)
	}
	if env.Producer == nil || env.Producer.Service != "collector" || env.Producer.Version != "2.0.0" {
		t.Fatalf("producer = %+v", env.Producer)
	}

	// The same string the Python test asserts for canonical_json(payload).
	want := "{\"delta\":-42,\"metric\":\"latency_ms\",\"note\":\"naive é   quote\\\" back\\\\slash \\u0001 tab\\t\"," +
		"\"score\":87,\"tags\":[\"link\",\"uplink\"],\"window\":{\"end_ms\":9007199254740991,\"start_ms\":1}," +
		"\"\U0001F600\":\"astral\",\"￿\":\"bmp-high\"}"
	got, err := canonicalPayload(env.Payload)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != want {
		t.Fatalf("canonical payload mismatch:\n got %s\nwant %s", got, want)
	}
}
