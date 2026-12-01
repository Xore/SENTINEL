package maintenance

import (
	"testing"

	"github.com/Xore/analyseLaptop/backend/api/internal/identifiers"
)

// Every identifier this package mints must be valid under the shared contract.
func TestMintedIdentifiersMatchSharedContract(t *testing.T) {
	schema, err := identifiers.Load()
	if err != nil {
		t.Fatal(err)
	}
	for _, def := range []string{"maintenance_window_id", "audit_id"} {
		for range 200 {
			value, err := newUUID()
			if err != nil {
				t.Fatal(err)
			}
			if err := schema.Check(def, value); err != nil {
				t.Fatalf("minted %s %q is not schema-valid: %v", def, value, err)
			}
		}
	}
}
