package metricquery

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// catalogFile is the part of contracts/metrics/catalog-v1.json this package
// needs: every family's name and type.
type catalogFile struct {
	Metrics []struct {
		Name string `json:"name"`
		Type string `json:"type"`
	} `json:"metrics"`
}

// loadQueryableFromCatalog returns the names the catalog says the range API
// must accept: every canonical family, plus the _bucket, _count and _sum
// projections of each histogram family (docs/contracts/METRICS.md, Site API
// query catalogue).
func loadQueryableFromCatalog(t *testing.T) map[string]bool {
	t.Helper()
	path := filepath.Join("..", "..", "..", "..", "contracts", "metrics", "catalog-v1.json")
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read metric catalog: %v", err)
	}
	var catalog catalogFile
	if err := json.Unmarshal(data, &catalog); err != nil {
		t.Fatalf("parse metric catalog: %v", err)
	}
	queryable := make(map[string]bool)
	for _, metric := range catalog.Metrics {
		queryable[metric.Name] = true
		if metric.Type != "histogram" {
			continue
		}
		for _, suffix := range []string{"_bucket", "_count", "_sum"} {
			queryable[metric.Name+suffix] = true
		}
	}
	return queryable
}

// TestMetricCatalogIsSubsetOfCatalogFile fails when the range API accepts a
// name the shared catalog does not define.
func TestMetricCatalogIsSubsetOfCatalogFile(t *testing.T) {
	queryable := loadQueryableFromCatalog(t)
	for name := range metricCatalog {
		if !queryable[name] {
			t.Errorf("metricquery accepts %q, which contracts/metrics/catalog-v1.json does not define", name)
		}
	}
}

// TestMetricCatalogMatchesCatalogFileExactly fails when the catalog defines a
// queryable name the range API does not accept. Together with the subset test
// this makes the two lists identical, as METRICS.md states.
func TestMetricCatalogMatchesCatalogFileExactly(t *testing.T) {
	queryable := loadQueryableFromCatalog(t)
	if len(metricCatalog) != len(queryable) {
		t.Errorf("metricquery accepts %d names, catalog defines %d queryable names",
			len(metricCatalog), len(queryable))
	}
	for name := range queryable {
		if _, ok := metricCatalog[name]; !ok {
			t.Errorf("catalog queryable name %q is not accepted by metricquery", name)
		}
	}
	if got, want := len(QueryableMetrics()), len(metricCatalog); got != want {
		t.Errorf("QueryableMetrics returns %d names, metricCatalog holds %d", got, want)
	}
}
