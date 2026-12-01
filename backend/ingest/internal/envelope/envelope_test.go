package envelope

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strings"
	"testing"
)

const testEventID = "5b7e2f1a-9c3d-4e8f-a1b2-c3d4e5f6a7b8"

// baseDoc returns a well-formed envelope object whose content_sha256 is computed
// from canonical, the RFC 8785 form the caller asserts for payload.
func baseDoc(t *testing.T, payload string, canonical string) map[string]any {
	t.Helper()
	sum := sha256.Sum256([]byte(canonical))
	return map[string]any{
		"schema_version":  1,
		"event_id":        testEventID,
		"event_type":      "anomaly.detected",
		"occurred_at":     "2026-12-01T10:00:00.123456Z",
		"observed_at":     "2026-12-01T10:00:01.000000Z",
		"site_id":         "site-a",
		"idempotency_key": testEventID,
		"content_sha256":  hex.EncodeToString(sum[:]),
		"payload":         json.RawMessage(payload),
	}
}

func encode(t *testing.T, doc map[string]any) []byte {
	t.Helper()
	data, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func mustReject(t *testing.T, data []byte, wantField string) {
	t.Helper()
	_, err := Decode(data)
	if !errors.Is(err, ErrInvalid) {
		t.Fatalf("Decode accepted an invalid document (err=%v)", err)
	}
	if wantField != "" && !strings.Contains(err.Error(), wantField) {
		t.Fatalf("error %q does not name %q", err, wantField)
	}
}

func TestDecodeAcceptsWellFormedDocument(t *testing.T) {
	doc := baseDoc(t, `{ "b" : 1 , "a" : [2, true, null] }`, `{"a":[2,true,null],"b":1}`)
	doc["tenant_id"] = "tenant-acme"
	doc["collector_id"] = "collector-01"
	doc["correlation_id"] = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
	doc["producer"] = map[string]any{"service": "collector", "version": "2.0.0"}

	env, err := Decode(encode(t, doc))
	if err != nil {
		t.Fatalf("Decode: %v", err)
	}
	if env.TenantID != "tenant-acme" || env.Producer == nil || env.Producer.Version != "2.0.0" {
		t.Fatalf("optional fields not decoded: %+v", env)
	}
	if !env.ObservedAt.After(env.OccurredAt) {
		t.Fatalf("timestamps not parsed in order: %s %s", env.OccurredAt, env.ObservedAt)
	}
}

func TestChecksumCoversCanonicalPayloadNotSourceBytes(t *testing.T) {
	// Same logical payload, different whitespace and member order: one checksum.
	doc := baseDoc(t, `{"z":"x","a":1}`, `{"a":1,"z":"x"}`)
	if _, err := Decode(encode(t, doc)); err != nil {
		t.Fatalf("canonical checksum rejected: %v", err)
	}
}

func TestChecksumMismatchIsRejected(t *testing.T) {
	doc := baseDoc(t, `{"a":1}`, `{"a":2}`)
	mustReject(t, encode(t, doc), "content_sha256")
}

func TestUnicodeCanonicalizationMatchesRFC8785Escaping(t *testing.T) {
	// Go's encoding/json would escape U+2028 and HTML characters; RFC 8785 does not.
	got, err := canonicalPayload(json.RawMessage(`{"k":"<&> \u0001\"\\\/"}`))
	if err != nil {
		t.Fatal(err)
	}
	want := "{\"k\":\"<&> \\u0001\\\"\\\\/\"}"
	if string(got) != want {
		t.Fatalf("got %s want %s", got, want)
	}
}

func TestCanonicalKeyOrderIsUTF16(t *testing.T) {
	// U+1F600 is D83D DE00 in UTF-16, which sorts before U+FFFF; code-point order would not.
	got, err := canonicalPayload(json.RawMessage("{\"￿\":1,\"\U0001F600\":2}"))
	if err != nil {
		t.Fatal(err)
	}
	if want := "{\"\U0001F600\":2,\"￿\":1}"; string(got) != want {
		t.Fatalf("got %s want %s", got, want)
	}
}

func TestPayloadNumbersMustBeSafeIntegers(t *testing.T) {
	for _, payload := range []string{
		`{"x":1.5}`,
		`{"x":1.0}`,
		`{"x":1e3}`,
		`{"x":9007199254740992}`,
		`{"x":-9007199254740992}`,
	} {
		if _, err := canonicalPayload(json.RawMessage(payload)); err == nil {
			t.Fatalf("canonicalPayload accepted %s", payload)
		}
	}
	got, err := canonicalPayload(json.RawMessage(`{"max":9007199254740991,"neg":-0}`))
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != `{"max":9007199254740991,"neg":0}` {
		t.Fatalf("got %s", got)
	}
}

func TestDuplicateObjectKeysAreRejectedAtAnyDepth(t *testing.T) {
	doc := baseDoc(t, `{"a":1}`, `{"a":1}`)
	top := string(encode(t, doc))
	mustReject(t, []byte(strings.Replace(top, `"site_id":"site-a"`, `"site_id":"site-a","site_id":"site-b"`, 1)), "duplicate")
	nested := string(encode(t, baseDoc(t, `{"a":{"x":1}}`, `{"a":{"x":1}}`)))
	mustReject(t, []byte(strings.Replace(nested, `{"x":1}`, `{"x":1,"x":2}`, 1)), "duplicate")
}

func TestDocumentLevelDefects(t *testing.T) {
	valid := encode(t, baseDoc(t, `{}`, `{}`))
	cases := map[string][]byte{
		"trailing data": append(append([]byte{}, valid...), []byte(" {}")...),
		"invalid UTF-8": []byte("{\"site_id\":\"\xff\"}"),
		"not an object": []byte(`[]`),
		"null document": []byte(`null`),
		"truncated":     valid[:len(valid)-5],
	}
	for name, data := range cases {
		t.Run(name, func(t *testing.T) {
			mustReject(t, data, "")
		})
	}
}

func TestSchemaVersionMustBeTheExactIntegerOne(t *testing.T) {
	for _, raw := range []string{`1.0`, `"1"`, `2`, `true`, `null`} {
		doc := baseDoc(t, `{}`, `{}`)
		doc["schema_version"] = json.RawMessage(raw)
		mustReject(t, encode(t, doc), "schema_version")
	}
}

func TestTimestampsMustBeUTCWithZDesignator(t *testing.T) {
	for _, bad := range []string{
		"2026-12-01T10:00:00.123456+02:00",
		"2026-12-01T10:00:00.123456",
		"2026-13-01T10:00:00.000000Z",
		"0999-12-01T10:00:00.000000Z",
		"2026-12-01 10:00:00Z",
	} {
		doc := baseDoc(t, `{}`, `{}`)
		doc["observed_at"] = bad
		mustReject(t, encode(t, doc), "observed_at")
	}
}

func TestRequiredAndOptionalFieldRules(t *testing.T) {
	missing := baseDoc(t, `{}`, `{}`)
	delete(missing, "site_id")
	mustReject(t, encode(t, missing), "site_id")

	unknown := baseDoc(t, `{}`, `{}`)
	unknown["extra"] = true
	mustReject(t, encode(t, unknown), "extra")

	nullTenant := baseDoc(t, `{}`, `{}`)
	nullTenant["tenant_id"] = nil
	mustReject(t, encode(t, nullTenant), "tenant_id")

	emptyTenant := baseDoc(t, `{}`, `{}`)
	emptyTenant["tenant_id"] = ""
	mustReject(t, encode(t, emptyTenant), "tenant_id")

	mismatchedKey := baseDoc(t, `{}`, `{}`)
	mismatchedKey["idempotency_key"] = "some-other-key-0001"
	mustReject(t, encode(t, mismatchedKey), "idempotency_key")
}

func TestProducerMustHaveExactlyServiceAndVersion(t *testing.T) {
	noVersion := baseDoc(t, `{}`, `{}`)
	noVersion["producer"] = map[string]any{"service": "collector"}
	mustReject(t, encode(t, noVersion), "producer")

	extra := baseDoc(t, `{}`, `{}`)
	extra["producer"] = map[string]any{"service": "collector", "version": "2", "host": "x"}
	mustReject(t, encode(t, extra), "producer")
}

func TestErrorsNameTheFieldWithoutEchoingTheValue(t *testing.T) {
	doc := baseDoc(t, `{}`, `{}`)
	doc["site_id"] = "Secret-Site-Value"
	_, err := Decode(encode(t, doc))
	if err == nil {
		t.Fatal("uppercase site_id accepted")
	}
	if strings.Contains(err.Error(), "Secret-Site-Value") {
		t.Fatalf("error echoes the rejected value: %v", err)
	}
	if !strings.Contains(err.Error(), "site_id") {
		t.Fatalf("error does not name the field: %v", err)
	}
}
