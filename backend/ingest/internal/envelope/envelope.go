// Package envelope decodes and validates the durable event envelope
// (schema_version 1) described in docs/contracts/EVENTS.md.
//
// The machine-readable contract is docs/contracts/event-envelope.schema.json.
// Decode applies every rule the schema expresses, plus the rules it cannot:
// the content_sha256 checksum over the RFC 8785 canonical payload, integer-only
// payload numbers, and duplicate-key rejection. The Python producer
// (collector/events/envelope.py) implements the same rules; the shared fixtures
// under docs/contracts/fixtures/event-envelope keep the two in step.
package envelope

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"time"
	"unicode/utf8"
)

// SchemaVersion is the only envelope major version this package implements.
// Consumers reject any other value and quarantine rather than reinterpret it.
const SchemaVersion = 1

// ErrInvalid is wrapped by every validation failure from Decode.
var ErrInvalid = errors.New("invalid event envelope")

var (
	uuidRE           = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[47][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)
	dnsLabelRE       = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$`)
	eventTypeRE      = regexp.MustCompile(`^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$`)
	idempotencyKeyRE = regexp.MustCompile(`^[A-Za-z0-9._:-]{16,128}$`)
	timestampRE      = regexp.MustCompile(`^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z$`)
	sha256RE         = regexp.MustCompile(`^[a-f0-9]{64}$`)
)

// Report the alphabetically first missing field, matching the Python decoder.
var requiredFields = []string{
	"content_sha256",
	"event_id",
	"event_type",
	"idempotency_key",
	"observed_at",
	"occurred_at",
	"payload",
	"schema_version",
	"site_id",
}

var optionalFields = []string{
	"tenant_id",
	"collector_id",
	"correlation_id",
	"producer",
}

// Producer identifies the component that created the envelope. Both fields are
// required when the object is present.
type Producer struct {
	Service string
	Version string
}

// Envelope is a decoded, validated event. Timestamps are UTC. Optional string
// fields are empty when absent from the document.
type Envelope struct {
	SchemaVersion  int
	EventID        string
	EventType      string
	OccurredAt     time.Time
	ObservedAt     time.Time
	TenantID       string
	SiteID         string
	CollectorID    string
	IdempotencyKey string
	CorrelationID  string
	Producer       *Producer
	ContentSHA256  string
	// Payload is the payload object exactly as received. ContentSHA256 covers its
	// canonical form, not these bytes.
	Payload json.RawMessage
}

// Decode parses and validates one envelope document. Every failure wraps
// ErrInvalid. Error messages name the offending field but never echo its value,
// so rejected payloads cannot leak into logs.
func Decode(data []byte) (*Envelope, error) {
	if !utf8.Valid(data) {
		return nil, invalid("document", "is not valid UTF-8")
	}
	if err := rejectLoneSurrogates(data); err != nil {
		return nil, invalid("document", err.Error())
	}
	if err := rejectDuplicateKeys(data); err != nil {
		if errors.Is(err, errPayloadDepth) {
			return nil, invalid("payload", err.Error())
		}
		if errors.Is(err, errDuplicateMember) {
			return nil, invalid("document", err.Error())
		}
		return nil, invalid("document", errMalformedJSON.Error())
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil || fields == nil {
		return nil, invalid("document", "must be a JSON object")
	}
	if err := checkMembers(fields); err != nil {
		return nil, err
	}

	env := &Envelope{}
	if err := checkSchemaVersion(fields["schema_version"]); err != nil {
		return nil, err
	}
	env.SchemaVersion = SchemaVersion

	var err error
	if env.EventID, err = stringField(fields, "event_id", uuidRE); err != nil {
		return nil, err
	}
	if env.EventType, err = stringField(fields, "event_type", eventTypeRE); err != nil {
		return nil, err
	}
	if len(env.EventType) > 128 {
		return nil, invalid("event_type", "must be at most 128 characters")
	}
	if env.OccurredAt, err = timestampField(fields, "occurred_at"); err != nil {
		return nil, err
	}
	if env.ObservedAt, err = timestampField(fields, "observed_at"); err != nil {
		return nil, err
	}
	if env.SiteID, err = stringField(fields, "site_id", dnsLabelRE); err != nil {
		return nil, err
	}
	if env.TenantID, err = optionalString(fields, "tenant_id", dnsLabelRE); err != nil {
		return nil, err
	}
	if env.CollectorID, err = optionalString(fields, "collector_id", dnsLabelRE); err != nil {
		return nil, err
	}
	if env.CorrelationID, err = optionalString(fields, "correlation_id", uuidRE); err != nil {
		return nil, err
	}
	if _, ok := fields["producer"]; ok {
		if env.Producer, err = decodeProducer(fields["producer"]); err != nil {
			return nil, err
		}
	}
	if env.IdempotencyKey, err = stringField(fields, "idempotency_key", idempotencyKeyRE); err != nil {
		return nil, err
	}
	if env.IdempotencyKey != env.EventID {
		return nil, invalid("idempotency_key", "must equal event_id")
	}
	if env.ContentSHA256, err = stringField(fields, "content_sha256", sha256RE); err != nil {
		return nil, err
	}
	if err := checkPayloadChecksum(fields["payload"], env.ContentSHA256); err != nil {
		return nil, err
	}
	env.Payload = fields["payload"]
	return env, nil
}

func checkMembers(fields map[string]json.RawMessage) error {
	known := make(map[string]bool, len(requiredFields)+len(optionalFields))
	for _, name := range requiredFields {
		known[name] = true
	}
	for _, name := range optionalFields {
		known[name] = true
	}
	for name := range fields {
		if !known[name] {
			return invalid("document", "unknown top-level member")
		}
	}
	for _, name := range requiredFields {
		if _, ok := fields[name]; !ok {
			return invalid(name, "missing required field")
		}
	}
	return nil
}

func checkSchemaVersion(raw json.RawMessage) error {
	// A literal comparison, not a numeric one: "1.0" and "\"1\"" are rejected, so
	// the consumer never normalizes a version it did not receive exactly.
	if string(raw) != "1" {
		return invalid("schema_version", fmt.Sprintf("unsupported; this consumer implements version %d", SchemaVersion))
	}
	return nil
}

func checkPayloadChecksum(raw json.RawMessage, want string) error {
	if len(raw) == 0 || raw[0] != '{' {
		return invalid("payload", "must be a JSON object")
	}
	canonical, err := canonicalPayload(raw)
	if err != nil {
		return invalid("payload", err.Error())
	}
	sum := sha256.Sum256(canonical)
	if hex.EncodeToString(sum[:]) != want {
		return invalid("content_sha256", "does not match the canonical payload")
	}
	return nil
}

func decodeProducer(raw json.RawMessage) (*Producer, error) {
	if len(raw) == 0 || raw[0] != '{' {
		return nil, invalid("producer", "must be a JSON object")
	}
	var members map[string]json.RawMessage
	if err := json.Unmarshal(raw, &members); err != nil {
		return nil, invalid("producer", "must be a JSON object")
	}
	for name := range members {
		if name != "service" && name != "version" {
			return nil, invalid("producer", "unknown member")
		}
	}
	for _, name := range []string{"service", "version"} {
		if _, ok := members[name]; !ok {
			return nil, invalid("producer", "must have exactly service and version")
		}
	}
	service, err := boundedString(members, "service", "producer.service", 64)
	if err != nil {
		return nil, err
	}
	version, err := boundedString(members, "version", "producer.version", 64)
	if err != nil {
		return nil, err
	}
	return &Producer{Service: service, Version: version}, nil
}

// stringField returns a required string member that matches pattern.
func stringField(fields map[string]json.RawMessage, name string, pattern *regexp.Regexp) (string, error) {
	raw, ok := fields[name]
	if !ok {
		return "", invalid(name, "missing required field")
	}
	value, err := jsonString(raw, name)
	if err != nil {
		return "", err
	}
	if !pattern.MatchString(value) {
		return "", invalid(name, "does not match the contract")
	}
	return value, nil
}

// optionalString returns "" when the member is absent. A present member must
// still be a string matching pattern, so an explicit null is rejected.
func optionalString(fields map[string]json.RawMessage, name string, pattern *regexp.Regexp) (string, error) {
	if _, ok := fields[name]; !ok {
		return "", nil
	}
	return stringField(fields, name, pattern)
}

func boundedString(members map[string]json.RawMessage, name, label string, max int) (string, error) {
	raw, ok := members[name]
	if !ok {
		return "", invalid(label, "missing required field")
	}
	value, err := jsonString(raw, label)
	if err != nil {
		return "", err
	}
	if n := utf8.RuneCountInString(value); n < 1 || n > max {
		return "", invalid(label, fmt.Sprintf("must be 1-%d characters", max))
	}
	return value, nil
}

func timestampField(fields map[string]json.RawMessage, name string) (time.Time, error) {
	text, err := stringField(fields, name, timestampRE)
	if err != nil {
		return time.Time{}, err
	}
	ts, err := time.Parse(time.RFC3339Nano, text)
	if err != nil {
		return time.Time{}, invalid(name, "is not a valid timestamp")
	}
	if ts.Year() < 1000 {
		return time.Time{}, invalid(name, "year must be four digits")
	}
	return ts.UTC(), nil
}

// jsonString requires raw to be a JSON string. json.Unmarshal alone would accept
// null and leave the zero value, so the first byte is checked explicitly.
func jsonString(raw json.RawMessage, name string) (string, error) {
	var value string
	if len(raw) == 0 || raw[0] != '"' || json.Unmarshal(raw, &value) != nil {
		return "", invalid(name, "must be a string")
	}
	return value, nil
}

func invalid(field, reason string) error {
	return fmt.Errorf("%w: %s: %s", ErrInvalid, field, reason)
}
