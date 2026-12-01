package identifiers

import (
	"testing"
)

func TestEveryDefHasFixtureAndEveryFixtureHasDef(t *testing.T) {
	schema, err := Load()
	if err != nil {
		t.Fatal(err)
	}
	fixtures, err := LoadFixtures()
	if err != nil {
		t.Fatal(err)
	}
	seen := map[string]bool{}
	for _, fixture := range fixtures {
		seen[fixture.Identifier] = true
	}
	for _, def := range schema.Defs() {
		if !seen[def] {
			t.Errorf("$defs/%s has no fixture file", def)
		}
		delete(seen, def)
	}
	for name := range seen {
		t.Errorf("fixture %s has no $defs entry", name)
	}
}

func TestFixturesAgreeWithSchema(t *testing.T) {
	schema, err := Load()
	if err != nil {
		t.Fatal(err)
	}
	fixtures, err := LoadFixtures()
	if err != nil {
		t.Fatal(err)
	}
	for _, fixture := range fixtures {
		t.Run(fixture.Identifier, func(t *testing.T) {
			if len(fixture.Valid) == 0 || len(fixture.Invalid) == 0 {
				t.Fatal("fixture needs both valid and invalid cases")
			}
			for _, value := range fixture.Valid {
				if err := schema.Check(fixture.Identifier, value); err != nil {
					t.Errorf("valid %q rejected: %v", value, err)
				}
			}
			for _, value := range fixture.Invalid {
				if err := schema.Check(fixture.Identifier, value); err == nil {
					t.Errorf("invalid %q accepted", value)
				}
			}
		})
	}
}
