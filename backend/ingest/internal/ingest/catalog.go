package ingest

import (
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"

	commonpb "go.opentelemetry.io/proto/otlp/common/v1"
	metricspb "go.opentelemetry.io/proto/otlp/metrics/v1"
)

// The ingest Docker build context is the Go module. Keep its embedded copy
// synchronized with the repository contract (checked by TestEmbeddedCatalog).
//
//go:generate cp ../../../../contracts/metrics/catalog-v1.json catalog-v1.json
//go:embed catalog-v1.json
var catalogJSON []byte

type valueRule struct {
	Values    []string
	Pattern   string
	MaxValues int `json:"max_values"`
	match     *regexp.Regexp
}

type attributeRule struct {
	valueRule
	Key      string   `json:"otlp_key"`
	Legacy   []string `json:"legacy_values"`
	Required bool
}

type metricRule struct {
	Name        string
	Required    []string             `json:"required_labels"`
	Optional    []string             `json:"optional_labels"`
	Constraints map[string]valueRule `json:"label_constraints"`
	Cardinality struct {
		MaxSeries int `json:"max_series_per_collector"`
	}
	labels map[string]valueRule
}

type catalogRules struct {
	resources map[string]attributeRule
	metrics   map[string]metricRule
}

var metricCatalog = loadCatalog()

func loadCatalog() catalogRules {
	var source struct {
		Resources   []attributeRule      `json:"resource_attributes"`
		Definitions map[string]valueRule `json:"label_definitions"`
		Metrics     []metricRule
		Aliases     []struct{ Name, Canonical string } `json:"legacy_aliases"`
	}
	if err := json.Unmarshal(catalogJSON, &source); err != nil {
		panic(err)
	}
	catalog := catalogRules{make(map[string]attributeRule), make(map[string]metricRule)}
	for _, rule := range source.Resources {
		rule.Values = append(rule.Values, rule.Legacy...)
		if rule.Pattern != "" {
			rule.match = regexp.MustCompile(rule.Pattern)
		}
		catalog.resources[rule.Key] = rule
	}
	for _, family := range source.Metrics {
		family.labels = make(map[string]valueRule)
		for _, label := range slices.Concat(family.Required, family.Optional) {
			rule := source.Definitions[label]
			override := family.Constraints[label]
			if len(override.Values) > 0 {
				rule.Values = override.Values
			}
			if override.MaxValues > 0 {
				rule.MaxValues = override.MaxValues
			}
			if rule.Pattern != "" {
				rule.match = regexp.MustCompile(rule.Pattern)
			}
			family.labels[label] = rule
		}
		catalog.metrics[family.Name] = family
	}
	for _, alias := range source.Aliases {
		catalog.metrics[alias.Name] = catalog.metrics[alias.Canonical]
	}
	return catalog
}

func (r valueRule) allows(v string) bool {
	return v != "" && (len(r.Values) == 0 || slices.Contains(r.Values, v)) && (r.match == nil || r.match.MatchString(v))
}

func (c catalogRules) resourceValues(attrs []*commonpb.KeyValue) (map[string]string, error) {
	values := make(map[string]string, len(c.resources))
	for _, attr := range attrs {
		key := attr.GetKey()
		rule, allowed := c.resources[key]
		if !allowed {
			return nil, errors.New("resource attribute outside metric catalog")
		}
		v := attr.GetValue().GetStringValue()
		if _, dup := values[key]; dup || !rule.allows(v) {
			return nil, fmt.Errorf("invalid or duplicate resource attribute %s", key)
		}
		values[key] = v
	}
	for key, rule := range c.resources {
		if rule.Required && values[key] == "" {
			return nil, fmt.Errorf("missing required resource attribute %s", key)
		}
	}
	return values, nil
}

// One export is authenticated as a single collector. Share counts across all
// its resource, scope, and repeated metric messages within the request.
type countKey struct{ family, label string }
type batchCounts map[countKey]map[string]struct{}

func (counts batchCounts) within(family, label, value string, limit int) bool {
	if limit == 0 {
		return true
	}
	key := countKey{family, label}
	values := counts[key]
	if values == nil {
		values = make(map[string]struct{})
		counts[key] = values
	}
	values[value] = struct{}{}
	return len(values) <= limit
}

func (r metricRule) checkPoint(attrs []*commonpb.KeyValue, counts batchCounts) error {
	values := make(map[string]string, len(r.labels))
	for _, attr := range attrs {
		key := attr.GetKey()
		rule, ok := r.labels[key]
		if !ok {
			return errors.New("point label outside metric family")
		}
		v := attr.GetValue().GetStringValue()
		if _, dup := values[key]; dup || !rule.allows(v) {
			return fmt.Errorf("invalid or duplicate point label %s", key)
		}
		if !counts.within(r.Name, key, v, rule.MaxValues) {
			return fmt.Errorf("too many distinct values for %s", key)
		}
		values[key] = v
	}
	var series strings.Builder
	for _, key := range r.Required {
		if values[key] == "" {
			return fmt.Errorf("missing required point label %s", key)
		}
		series.WriteString(values[key])
		series.WriteByte(0)
	}
	for _, key := range r.Optional {
		series.WriteString(values[key])
		series.WriteByte(0)
	}
	if !counts.within(r.Name, "", series.String(), r.Cardinality.MaxSeries) {
		return errors.New("metric family series budget exceeded")
	}
	return nil
}

func checkPoints[P interface{ GetAttributes() []*commonpb.KeyValue }](points []P, rule metricRule, counts batchCounts) error {
	for _, p := range points {
		if err := rule.checkPoint(p.GetAttributes(), counts); err != nil {
			return err
		}
		if with, ok := any(p).(interface{ GetExemplars() []*metricspb.Exemplar }); ok {
			for _, ex := range with.GetExemplars() {
				if len(ex.GetFilteredAttributes()) != 0 {
					return errors.New("exemplar attributes outside the metric catalog")
				}
			}
		}
	}
	return nil
}

func (c catalogRules) validateMetric(m *metricspb.Metric, counts batchCounts) error {
	rule, allowed := c.metrics[m.GetName()]
	if !allowed {
		return errors.New("metric family outside catalog")
	}
	if len(m.GetMetadata()) != 0 {
		return errors.New("metric metadata attributes outside catalog")
	}
	switch d := m.GetData().(type) {
	case *metricspb.Metric_Gauge:
		return checkPoints(d.Gauge.GetDataPoints(), rule, counts)
	case *metricspb.Metric_Sum:
		return checkPoints(d.Sum.GetDataPoints(), rule, counts)
	case *metricspb.Metric_Histogram:
		return checkPoints(d.Histogram.GetDataPoints(), rule, counts)
	case *metricspb.Metric_ExponentialHistogram:
		return checkPoints(d.ExponentialHistogram.GetDataPoints(), rule, counts)
	case *metricspb.Metric_Summary:
		return checkPoints(d.Summary.GetDataPoints(), rule, counts)
	default:
		return errors.New("missing metric data")
	}
}
