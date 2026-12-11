package envelope

import (
	"bytes"
	"encoding/json"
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

// Shared fixtures. The Python producer (collector/events/envelope.py) writes the
// valid/ files, and collector/tests/events/test_fixtures.py generates every file
// here and checks it byte for byte. manifest.json gives the expected error field
// for each invalid fixture; the Python test reads the same file.
const fixtureDir = contractDir + "/fixtures/event-envelope"

type fixtureExpectation struct {
	SchemaField  string `json:"schema_field"`
	DecoderField string `json:"decoder_field"`
}

type fixtureManifest struct {
	Invalid        map[string]fixtureExpectation `json:"invalid"`
	InvalidDecoder map[string]fixtureExpectation `json:"invalid_decoder"`
}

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

func loadManifest(t *testing.T) fixtureManifest {
	t.Helper()
	var manifest fixtureManifest
	data := readFixture(t, filepath.Join(fixtureDir, "manifest.json"))
	if err := json.Unmarshal(data, &manifest); err != nil {
		t.Fatalf("manifest: %v", err)
	}
	return manifest
}

// fixtureNames returns the file names in one fixture directory, sorted.
func fixtureNames(t *testing.T, kind string) []string {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(fixtureDir, kind, "*.json"))
	if err != nil {
		t.Fatal(err)
	}
	if len(files) == 0 {
		t.Fatalf("no %s fixtures under %s", kind, fixtureDir)
	}
	names := make([]string, 0, len(files))
	for _, file := range files {
		names = append(names, filepath.Base(file))
	}
	sort.Strings(names)
	return names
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
	for _, name := range fixtureNames(t, "valid") {
		if strings.HasPrefix(name, "py-") {
			pythonProduced++
		}
		t.Run(name, func(t *testing.T) {
			data := readFixture(t, filepath.Join(fixtureDir, "valid", name))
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

// TestInvalidFixturesBreakOneSchemaRule checks that the schema and the decoder
// both reject each fixture, and that each names the expected field.
func TestInvalidFixturesBreakOneSchemaRule(t *testing.T) {
	schema := loadSchema(t)
	manifest := loadManifest(t)
	names := fixtureNames(t, "invalid")
	if got := sortedKeys(manifest.Invalid); !equalStrings(got, names) {
		t.Fatalf("manifest lists %v, directory holds %v", got, names)
	}
	for _, name := range names {
		expect := manifest.Invalid[name]
		t.Run(name, func(t *testing.T) {
			data := readFixture(t, filepath.Join(fixtureDir, "invalid", name))
			err := schemaVerdict(t, schema, data)
			if err == nil {
				t.Fatal("schema accepts an invalid fixture")
			}
			if !strings.Contains(err.Error(), expect.SchemaField) {
				t.Fatalf("schema error does not name %q: %v", expect.SchemaField, err)
			}
			_, err = Decode(data)
			if !errors.Is(err, ErrInvalid) {
				t.Fatalf("Decode accepted an invalid fixture: %v", err)
			}
			if !strings.HasPrefix(err.Error(), errPrefix+expect.DecoderField+": ") {
				t.Fatalf("decoder error does not start with field %q: %v", expect.DecoderField, err)
			}
		})
	}
}

// TestInvalidDecoderFixturesBreakOneDecoderRule checks fixtures the schema cannot
// reject: the schema must accept each, and the decoder must name the field.
func TestInvalidDecoderFixturesBreakOneDecoderRule(t *testing.T) {
	schema := loadSchema(t)
	manifest := loadManifest(t)
	names := fixtureNames(t, "invalid-decoder")
	if got := sortedKeys(manifest.InvalidDecoder); !equalStrings(got, names) {
		t.Fatalf("manifest lists %v, directory holds %v", got, names)
	}
	for _, name := range names {
		expect := manifest.InvalidDecoder[name]
		t.Run(name, func(t *testing.T) {
			data := readFixture(t, filepath.Join(fixtureDir, "invalid-decoder", name))
			if err := schemaVerdict(t, schema, data); err != nil {
				t.Fatalf("schema rejects a decoder-only fixture: %v", err)
			}
			_, err := Decode(data)
			if !errors.Is(err, ErrInvalid) {
				t.Fatalf("Decode accepted a decoder-only fixture: %v", err)
			}
			if !strings.HasPrefix(err.Error(), errPrefix+expect.DecoderField+": ") {
				t.Fatalf("decoder error does not start with field %q: %v", expect.DecoderField, err)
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

func sortedKeys(m map[string]fixtureExpectation) []string {
	keys := make([]string, 0, len(m))
	for key := range m {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	return keys
}

func equalStrings(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// TestTypedPayloadContracts exercises the same payload cases and archived
// producer envelopes as the Python suite. Resolve the identifier schema locally.
func TestTypedPayloadContracts(t *testing.T) {
	compiler := jsonschema.NewCompiler()
	compiler.AssertFormat()
	identifiers, err := jsonschema.UnmarshalJSON(bytes.NewReader(readFixture(t,
		"../../../../contracts/identifiers-v1.schema.json")))
	if err != nil {
		t.Fatal(err)
	}
	if err := compiler.AddResource("https://sentinel.local/schemas/identifiers-v1.json", identifiers); err != nil {
		t.Fatal(err)
	}

	var cases map[string]struct {
		Valid   []json.RawMessage `json:"valid"`
		Invalid []json.RawMessage `json:"invalid"`
	}
	if err := json.Unmarshal(readFixture(t, contractDir+"/fixtures/event-payloads-v1.json"), &cases); err != nil {
		t.Fatal(err)
	}
	directory := filepath.Join(contractDir, "event-payloads", "v1")
	paths, err := filepath.Glob(filepath.Join(directory, "*.schema.json"))
	if err != nil || len(paths) == 0 || len(paths) != len(cases) {
		t.Fatalf("payload schemas: %d files, %d fixture groups, glob error %v", len(paths), len(cases), err)
	}
	schemas := make(map[string]*jsonschema.Schema)
	for _, path := range paths {
		name := strings.TrimSuffix(filepath.Base(path), ".schema.json")
		examples := cases[name]
		if len(examples.Valid) == 0 || len(examples.Invalid) == 0 {
			t.Fatalf("%s: expected both valid and invalid payload fixtures", name)
		}
		schema, err := compiler.Compile(path)
		if err != nil {
			t.Fatal(err)
		}
		schemas[name] = schema
		t.Run(name, func(t *testing.T) {
			for i, data := range examples.Valid {
				if err := schemaVerdict(t, schema, data); err != nil {
					t.Fatalf("valid[%d]: %v", i, err)
				}
			}
			for i, data := range examples.Invalid {
				if schemaVerdict(t, schema, data) == nil {
					t.Errorf("accepted invalid[%d]", i)
				}
			}
		})
	}
	for _, name := range fixtureNames(t, "valid") {
		var event struct {
			EventType string          `json:"event_type"`
			Payload   json.RawMessage `json:"payload"`
		}
		if err := json.Unmarshal(readFixture(t, filepath.Join(fixtureDir, "valid", name)), &event); err != nil {
			t.Fatal(err)
		}
		schema := schemas[event.EventType]
		if schema == nil {
			t.Fatalf("%s: missing payload schema for %s", name, event.EventType)
		}
		if err := schemaVerdict(t, schema, event.Payload); err != nil {
			t.Errorf("%s: %v", name, err)
		}
	}
}
