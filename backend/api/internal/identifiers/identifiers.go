// Package identifiers loads the shared identifier contract
// (contracts/identifiers-v1.schema.json) and its fixtures
// (docs/contracts/fixtures/identifiers). It is test support only: the tests
// in this module use it to check that the identifiers the API mints are valid
// under the contract. Production code does not import it.
package identifiers

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"

	"github.com/santhosh-tekuri/jsonschema/v6"
)

// Paths are relative to this package: backend/api/internal/identifiers.
const (
	schemaPath      = "../../../../contracts/identifiers-v1.schema.json"
	fixtureDirPath  = "../../../../docs/contracts/fixtures/identifiers"
	schemaResource  = "https://sentinel.local/schemas/identifiers-v1.json"
	fixtureFileGlob = "*.json"
)

// Schema is the compiled identifier contract. Each $defs entry is compiled on
// its own, so a check names exactly one identifier kind.
type Schema struct {
	compiler *jsonschema.Compiler
	defs     []string
}

// Fixture is one identifier kind's valid and invalid cases.
type Fixture struct {
	Identifier  string   `json:"identifier"`
	Description string   `json:"description"`
	Valid       []string `json:"valid"`
	Invalid     []string `json:"invalid"`
}

// Load compiles the identifier schema from the repository.
func Load() (*Schema, error) {
	raw, err := os.ReadFile(schemaPath)
	if err != nil {
		return nil, fmt.Errorf("read identifier schema: %w", err)
	}
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		return nil, fmt.Errorf("decode identifier schema: %w", err)
	}
	defsRaw, ok := doc["$defs"].(map[string]any)
	if !ok {
		return nil, fmt.Errorf("identifier schema has no $defs object")
	}
	defs := make([]string, 0, len(defsRaw))
	for name := range defsRaw {
		defs = append(defs, name)
	}
	sort.Strings(defs)

	compiler := jsonschema.NewCompiler()
	compiler.DefaultDraft(jsonschema.Draft2020)
	compiler.AssertFormat()
	if err := compiler.AddResource(schemaResource, doc); err != nil {
		return nil, fmt.Errorf("register identifier schema: %w", err)
	}
	return &Schema{compiler: compiler, defs: defs}, nil
}

// Defs returns the identifier kinds defined by the schema, sorted.
func (s *Schema) Defs() []string {
	return append([]string(nil), s.defs...)
}

// Check returns nil when value is a valid instance of the named $defs entry.
func (s *Schema) Check(def, value string) error {
	schema, err := s.compiler.Compile(schemaResource + "#/$defs/" + def)
	if err != nil {
		return fmt.Errorf("compile %s: %w", def, err)
	}
	return schema.Validate(value)
}

// LoadFixtures reads every fixture file, sorted by identifier name.
func LoadFixtures() ([]Fixture, error) {
	paths, err := filepath.Glob(filepath.Join(fixtureDirPath, fixtureFileGlob))
	if err != nil {
		return nil, err
	}
	sort.Strings(paths)
	fixtures := make([]Fixture, 0, len(paths))
	for _, path := range paths {
		raw, err := os.ReadFile(path)
		if err != nil {
			return nil, fmt.Errorf("read fixture %s: %w", path, err)
		}
		decoder := json.NewDecoder(bytes.NewReader(raw))
		decoder.DisallowUnknownFields()
		var fixture Fixture
		if err := decoder.Decode(&fixture); err != nil {
			return nil, fmt.Errorf("decode fixture %s: %w", path, err)
		}
		fixtures = append(fixtures, fixture)
	}
	return fixtures, nil
}

// FixtureFor returns the fixture for one identifier kind.
func FixtureFor(fixtures []Fixture, identifier string) (Fixture, bool) {
	for _, fixture := range fixtures {
		if fixture.Identifier == identifier {
			return fixture, true
		}
	}
	return Fixture{}, false
}
