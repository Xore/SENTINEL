package httpapi

import (
	"testing"

	"github.com/Xore/analyseLaptop/backend/api/internal/identifiers"
)

// The request ID minted per HTTP request must be valid under the shared contract.
func TestMintedRequestIDMatchesSharedContract(t *testing.T) {
	schema, err := identifiers.Load()
	if err != nil {
		t.Fatal(err)
	}
	for range 200 {
		value := newRequestID()
		if err := schema.Check("request_id", value); err != nil {
			t.Fatalf("minted request_id %q is not schema-valid: %v", value, err)
		}
	}
}
