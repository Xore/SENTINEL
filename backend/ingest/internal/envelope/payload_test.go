package envelope

import (
	"bytes"
	"os"
	"path/filepath"
	"testing"
)

func TestEmbeddedSchemasMatchContracts(t *testing.T) {
	paths, err := filepath.Glob(contractDir + "/event-payloads/v1/*.schema.json")
	if err != nil {
		t.Fatal(err)
	}
	paths = append(paths, "../../../../contracts/identifiers-v1.schema.json")
	entries, err := schemaFiles.ReadDir("schemas")
	if err != nil || len(entries) != len(paths) {
		t.Fatalf("schema set differs: %d embedded, %d canonical, %v", len(entries), len(paths), err)
	}
	for _, path := range paths {
		want, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		got, err := schemaFiles.ReadFile("schemas/" + filepath.Base(path))
		if err != nil || !bytes.Equal(got, want) {
			t.Errorf("embedded %s differs from contract: %v", path, err)
		}
	}
}
