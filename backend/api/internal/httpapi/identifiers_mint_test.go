package httpapi

import (
	"errors"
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

type failedRandomSource struct{}

func (failedRandomSource) Read([]byte) (int, error) {
	return 0, errors.New("random source unavailable")
}

func TestRequestIDFallbackMatchesSharedContract(t *testing.T) {
	schema, err := identifiers.Load()
	if err != nil {
		t.Fatal(err)
	}
	first := newRequestIDFrom(failedRandomSource{})
	second := newRequestIDFrom(failedRandomSource{})
	if first == second {
		t.Fatal("fallback request IDs must be unique")
	}
	for _, value := range []string{first, second} {
		if err := schema.Check("request_id", value); err != nil {
			t.Fatalf("fallback request_id %q is not schema-valid: %v", value, err)
		}
	}
}
