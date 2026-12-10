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

// errPrefix is what every Decode error starts with, before the field name.
const errPrefix = "invalid event envelope: "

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
	if wantField != "" && !strings.HasPrefix(err.Error(), errPrefix+wantField+": ") {
		t.Fatalf("error %q does not start with the field %q", err, wantField)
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
	mustReject(t, []byte(strings.Replace(top, `"site_id":"site-a"`, `"site_id":"site-a","site_id":"site-b"`, 1)), "document")
	nested := string(encode(t, baseDoc(t, `{"a":{"x":1}}`, `{"a":{"x":1}}`)))
	mustReject(t, []byte(strings.Replace(nested, `{"x":1}`, `{"x":1,"x":2}`, 1)), "document")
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
	mustReject(t, encode(t, unknown), "document")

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

// TestErrorsNameTheFieldWithoutEchoingTheValue checks every rejection path that
// sees attacker-controlled input: scalar values, numbers, member names and
// document-level defects. Each error must name the field or the document part
// and must not repeat the secret token.
func TestErrorsNameTheFieldWithoutEchoingTheValue(t *testing.T) {
	const token = "SECRETTOKEN7"
	tokenDoc := func(mutate func(map[string]any)) []byte {
		doc := baseDoc(t, `{}`, `{}`)
		mutate(doc)
		return encode(t, doc)
	}
	cases := map[string]struct {
		data  []byte
		field string
	}{
		"site_id pattern": {tokenDoc(func(d map[string]any) { d["site_id"] = token }), "site_id"},
		"tenant_id null":  {tokenDoc(func(d map[string]any) { d["tenant_id"] = nil }), "tenant_id"},
		"unknown member":  {tokenDoc(func(d map[string]any) { d[token] = 1 }), "document"},
		"unknown producer member": {tokenDoc(func(d map[string]any) {
			d["producer"] = map[string]any{"service": "s", "version": "1", token: "x"}
		}), "producer"},
		"schema_version string": {tokenDoc(func(d map[string]any) { d["schema_version"] = token }), "schema_version"},
		"float payload number": {[]byte(strings.Replace(string(tokenDoc(func(d map[string]any) {
			d["payload"] = json.RawMessage(`{}`)
		})), `"payload":{}`, `"payload":{"x":7.123456789}`, 1)), "payload"},
		"out-of-range payload integer": {[]byte(strings.Replace(string(tokenDoc(func(d map[string]any) {
			d["payload"] = json.RawMessage(`{}`)
		})), `"payload":{}`, `"payload":{"x":90071992547409920001}`, 1)), "payload"},
		"duplicate payload key": {[]byte(strings.Replace(string(tokenDoc(func(d map[string]any) {
			d["payload"] = json.RawMessage(`{}`)
		})), `"payload":{}`, `"payload":{"`+token+`":1,"`+token+`":2}`, 1)), "document"},
		"syntax error": {[]byte(`{"` + token + `": }`), "document"},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			_, err := Decode(tc.data)
			if err == nil {
				t.Fatal("document accepted")
			}
			msg := err.Error()
			if !strings.HasPrefix(msg, errPrefix+tc.field+": ") {
				t.Fatalf("error %q does not start with the field %q", msg, tc.field)
			}
			for _, secret := range []string{token, "7.123456789", "90071992547409920001"} {
				if strings.Contains(msg, secret) {
					t.Fatalf("error %q echoes input %q", msg, secret)
				}
			}
		})
	}
}

// TestLoneSurrogateEscapesAreRejectedInDocuments pins the Go side of the shared
// rule: a surrogate escape must be half of a valid pair.
func TestLoneSurrogateEscapesAreRejectedInDocuments(t *testing.T) {
	for _, escape := range []string{`\ud800`, `\udc00`, `\ud800x`, `\ud800\u0041`, `\ud800\ud800`} {
		data := []byte(strings.Replace(string(encode(t, baseDoc(t, `{}`, `{}`))), `"payload":{}`, `"payload":{"s":"`+escape+`"}`, 1))
		mustReject(t, data, "document")
	}
}

func TestValidSurrogatePairDecodesToTheCodePoint(t *testing.T) {
	// Same content_sha256 as the literal emoji: the pair is just a spelling of U+1F600.
	emoji := "\U0001F600"
	literal := encode(t, baseDoc(t, `{"s":"`+emoji+`"}`, `{"s":"`+emoji+`"}`))
	escaped := strings.Replace(string(literal), emoji, `\ud83d\ude00`, 1)
	if _, err := Decode([]byte(escaped)); err != nil {
		t.Fatalf("valid pair rejected: %v", err)
	}
}

func TestEscapedBackslashBeforeUIsNotASurrogateEscape(t *testing.T) {
	doc := baseDoc(t, `{"s":"\\ud800"}`, `{"s":"\\ud800"}`)
	if _, err := Decode(encode(t, doc)); err != nil {
		t.Fatalf("escaped backslash rejected: %v", err)
	}
}

func TestIntegerLiteralBeyondDecoderLimitIsRejectedAsPayloadError(t *testing.T) {
	digits := strings.Repeat("1", 5000)
	data := []byte(strings.Replace(string(encode(t, baseDoc(t, `{}`, `{}`))), `"payload":{}`, `"payload":{"x":`+digits+`}`, 1))
	mustReject(t, data, "payload")
}

func TestIdempotencyKeyPatternAndLengthAreEnforced(t *testing.T) {
	// Checked before equality with event_id, so the pattern error is the one reported.
	for _, key := range []string{"short", strings.Repeat("a", 129)} {
		doc := baseDoc(t, `{}`, `{}`)
		doc["idempotency_key"] = key
		_, err := Decode(encode(t, doc))
		if !errors.Is(err, ErrInvalid) || err.Error() != errPrefix+"idempotency_key: does not match the contract" {
			t.Fatalf("unexpected idempotency key error: %v", err)
		}
	}
}

func TestDeeplyNestedDocumentIsRejectedWithoutPanic(t *testing.T) {
	const depth = 200000
	nested := `"payload":{"x":` + strings.Repeat("[", depth) + strings.Repeat("]", depth) + `}`
	data := []byte(strings.Replace(string(encode(t, baseDoc(t, `{}`, `{}`))), `"payload":{}`, nested, 1))
	mustReject(t, data, "payload")
}
