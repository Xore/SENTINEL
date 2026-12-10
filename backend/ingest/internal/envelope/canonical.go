package envelope

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"sort"
	"strconv"
	"unicode/utf16"
)

// maxSafeInteger is +/-(2**53 - 1), the largest integer every JSON consumer
// represents exactly (RFC 7493 I-JSON). Payload numbers are limited to it.
const maxSafeInteger = 1<<53 - 1

// The payload object counts as the first container.
const maxPayloadDepth = 64

// Fixed error values. Their text names a rule, never the input, so a rejected
// document cannot leak through an error message into logs.
var (
	errPayloadDepth    = errors.New("nesting too deep")
	errMalformedJSON   = errors.New("not valid JSON")
	errDuplicateMember = errors.New("duplicate object member name")
	errLoneSurrogate   = errors.New("lone surrogate escape")
	errNotInteger      = errors.New("numbers must be integers")
	errOutOfRange      = errors.New("integer is outside the safe range +/-(2**53-1)")
)

var integerLiteralRE = regexp.MustCompile(`^-?(0|[1-9][0-9]*)$`)

// escapeRE matches each backslash escape: `\uXXXX`, or one escaped character.
var escapeRE = regexp.MustCompile(`(?s)\\(u[0-9a-fA-F]{4}|.)`)

// canonicalPayload returns the RFC 8785 (JCS) encoding of a payload object, the
// exact bytes covered by content_sha256. Numbers must be integers within the
// safe range; floats, exponents and anything else non-integer are rejected so
// that the two implementations cannot disagree on number formatting.
func canonicalPayload(raw json.RawMessage) ([]byte, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var value any
	if err := dec.Decode(&value); err != nil {
		return nil, errMalformedJSON
	}
	var buf bytes.Buffer
	if err := writeCanonical(&buf, value); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

func writeCanonical(buf *bytes.Buffer, value any) error {
	switch v := value.(type) {
	case nil:
		buf.WriteString("null")
	case bool:
		if v {
			buf.WriteString("true")
		} else {
			buf.WriteString("false")
		}
	case string:
		writeCanonicalString(buf, v)
	case json.Number:
		text, err := canonicalInteger(v)
		if err != nil {
			return err
		}
		buf.WriteString(text)
	case []any:
		buf.WriteByte('[')
		for i, item := range v {
			if i > 0 {
				buf.WriteByte(',')
			}
			if err := writeCanonical(buf, item); err != nil {
				return err
			}
		}
		buf.WriteByte(']')
	case map[string]any:
		keys := make([]string, 0, len(v))
		for key := range v {
			keys = append(keys, key)
		}
		sort.Slice(keys, func(i, j int) bool { return utf16Less(keys[i], keys[j]) })
		buf.WriteByte('{')
		for i, key := range keys {
			if i > 0 {
				buf.WriteByte(',')
			}
			writeCanonicalString(buf, key)
			buf.WriteByte(':')
			if err := writeCanonical(buf, v[key]); err != nil {
				return err
			}
		}
		buf.WriteByte('}')
	default:
		return errors.New("unsupported JSON value")
	}
	return nil
}

func canonicalInteger(n json.Number) (string, error) {
	text := n.String()
	if !integerLiteralRE.MatchString(text) {
		return "", errNotInteger
	}
	value, err := strconv.ParseInt(text, 10, 64)
	if err != nil || value > maxSafeInteger || value < -maxSafeInteger {
		return "", errOutOfRange
	}
	return strconv.FormatInt(value, 10), nil
}

// writeCanonicalString applies the RFC 8785 string escaping: only quotation
// mark, reverse solidus and control characters are escaped. Go's encoding/json
// escapes more (HTML characters, U+2028/U+2029), which would change the hash.
func writeCanonicalString(buf *bytes.Buffer, s string) {
	buf.WriteByte('"')
	for _, r := range s {
		switch r {
		case '"':
			buf.WriteString(`\"`)
		case '\\':
			buf.WriteString(`\\`)
		case '\b':
			buf.WriteString(`\b`)
		case '\t':
			buf.WriteString(`\t`)
		case '\n':
			buf.WriteString(`\n`)
		case '\f':
			buf.WriteString(`\f`)
		case '\r':
			buf.WriteString(`\r`)
		default:
			if r < 0x20 {
				fmt.Fprintf(buf, `\u%04x`, r)
			} else {
				buf.WriteRune(r)
			}
		}
	}
	buf.WriteByte('"')
}

// utf16Less orders object members by UTF-16 code units, as RFC 8785 requires.
// Byte or rune order differs for characters above U+FFFF.
func utf16Less(a, b string) bool {
	ua := utf16.Encode([]rune(a))
	ub := utf16.Encode([]rune(b))
	for i := 0; i < len(ua) && i < len(ub); i++ {
		if ua[i] != ub[i] {
			return ua[i] < ub[i]
		}
	}
	return len(ua) < len(ub)
}

// rejectLoneSurrogates fails on a `\uD800`-style escape that is not part of a
// valid high/low surrogate pair. encoding/json would replace it with U+FFFD, and
// the Python producer rejects it, so both sides refuse it.
func rejectLoneSurrogates(data []byte) error {
	matches := escapeRE.FindAllSubmatchIndex(data, -1)
	for i := 0; i < len(matches); i++ {
		code, ok := escapedUnit(data, matches[i])
		if !ok || code < 0xD800 || code > 0xDFFF {
			continue
		}
		if code >= 0xDC00 {
			return errLoneSurrogate
		}
		if i+1 >= len(matches) || matches[i+1][0] != matches[i][1] {
			return errLoneSurrogate
		}
		low, ok := escapedUnit(data, matches[i+1])
		if !ok || low < 0xDC00 || low > 0xDFFF {
			return errLoneSurrogate
		}
		i++
	}
	return nil
}

// escapedUnit returns the UTF-16 code unit of a `\uXXXX` match, if it is one.
func escapedUnit(data []byte, match []int) (int, bool) {
	start, end := match[2], match[3]
	if start < 0 || end-start != 5 || data[start] != 'u' {
		return 0, false
	}
	value, err := strconv.ParseUint(string(data[start+1:end]), 16, 16)
	if err != nil {
		return 0, false
	}
	return int(value), true
}

// rejectDuplicateKeys walks the whole document and fails on any object that
// repeats a member name. encoding/json silently keeps the last value; the
// Python producer rejects duplicates, so the consumer must too.
func rejectDuplicateKeys(data []byte) error {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	if err := walkValue(dec, 0, false); err != nil {
		return err
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return errMalformedJSON
	}
	return nil
}

func walkValue(dec *json.Decoder, depth int, inPayload bool) error {
	tok, err := dec.Token()
	if err != nil {
		return errMalformedJSON
	}
	delim, ok := tok.(json.Delim)
	if !ok {
		return nil
	}
	// The top-level envelope is at depth zero. Only its payload can
	// legally reach this limit, but bound recursion for other fields too.
	if depth > maxPayloadDepth {
		if inPayload {
			return errPayloadDepth
		}
		return errMalformedJSON
	}
	switch delim {
	case '{':
		seen := make(map[string]struct{})
		for dec.More() {
			keyTok, err := dec.Token()
			if err != nil {
				return errMalformedJSON
			}
			key, _ := keyTok.(string)
			if _, dup := seen[key]; dup {
				return errDuplicateMember
			}
			seen[key] = struct{}{}
			if err := walkValue(dec, depth+1, inPayload || (depth == 0 && key == "payload")); err != nil {
				return err
			}
		}
	case '[':
		for dec.More() {
			if err := walkValue(dec, depth+1, inPayload); err != nil {
				return err
			}
		}
	}
	// Consume the closing delimiter.
	if _, err := dec.Token(); err != nil {
		return errMalformedJSON
	}
	return nil
}
