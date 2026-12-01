// Package apicontract loads the versioned site API contracts from contracts/api
// and compiles their schemas for contract tests. It is test support only: the
// HTTP handlers do not import it.
//
// Both documents are checked against the official meta-schemas vendored under
// testdata/ (OpenAPI 3.1.0 and AsyncAPI 3.0.0). Schemas are compiled with
// santhosh-tekuri/jsonschema/v6, which implements JSON Schema 2020-12 as used
// by OpenAPI 3.1. AsyncAPI's per-protocol binding schemas are fetched over HTTP
// by the meta-schema; they are stubbed with the true schema so the check runs
// offline. Binding objects in our document are therefore checked structurally
// only.
package apicontract

import (
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"strings"

	"github.com/santhosh-tekuri/jsonschema/v6"
)

const (
	// OpenAPIFile is the OpenAPI 3.1 document, relative to contracts/api.
	OpenAPIFile = "openapi-v1.json"
	// AsyncAPIFile is the AsyncAPI 3.0 document, relative to contracts/api.
	AsyncAPIFile = "asyncapi-v1.json"

	// contractBase is a synthetic base under which both documents are registered,
	// so relative $refs between them resolve without any network access.
	contractBase = "https://sentinel.invalid/contracts/api/"

	oasSchemaURL      = "https://spec.openapis.org/oas/3.1/schema/2022-10-07"
	oasDialectURL     = "https://spec.openapis.org/oas/3.1/dialect/base"
	asyncapiSchemaURL = "http://asyncapi.com/definitions/3.0.0/asyncapi.json"
	asyncapiBindings  = "http://asyncapi.com/bindings/"
)

//go:embed testdata/*.json
var metaSchemas embed.FS

// ErrorCodes is the single permitted error code for each documented error
// status (docs/contracts/API.md, Errors). Tests keep the documents and this
// table in agreement.
var ErrorCodes = map[int]string{
	400: "invalid_request",
	401: "unauthorized",
	403: "forbidden",
	404: "not_found",
	409: "conflict",
	503: "unavailable",
}

// Contracts is the loaded pair of documents plus a compiler that can resolve
// references between them.
type Contracts struct {
	OpenAPI  map[string]any
	AsyncAPI map[string]any
	// Root is the repository root that contains contracts/ and docs/.
	Root string

	docs     map[string]map[string]any
	compiler *jsonschema.Compiler
}

// Load reads both documents from the repository's contracts/api directory and
// registers them, with the meta-schemas, in a fresh compiler.
func Load() (*Contracts, error) {
	dir, err := findContractsDir()
	if err != nil {
		return nil, err
	}
	openAPI, err := readJSONFile(filepath.Join(dir, OpenAPIFile))
	if err != nil {
		return nil, err
	}
	asyncAPI, err := readJSONFile(filepath.Join(dir, AsyncAPIFile))
	if err != nil {
		return nil, err
	}

	compiler := jsonschema.NewCompiler()
	compiler.DefaultDraft(jsonschema.Draft2020)
	compiler.AssertFormat()
	compiler.UseLoader(bindingStub{})

	for _, meta := range []struct{ url, file string }{
		{oasSchemaURL, "oas-3.1-schema.json"},
		{oasDialectURL, "oas-3.1-dialect-base.json"},
		{asyncapiSchemaURL, "asyncapi-3.0-schema.json"},
	} {
		doc, err := readEmbedded(meta.file)
		if err != nil {
			return nil, err
		}
		if err := compiler.AddResource(meta.url, doc); err != nil {
			return nil, fmt.Errorf("register %s: %w", meta.file, err)
		}
	}
	if err := compiler.AddResource(contractBase+OpenAPIFile, openAPI); err != nil {
		return nil, fmt.Errorf("register %s: %w", OpenAPIFile, err)
	}
	if err := compiler.AddResource(contractBase+AsyncAPIFile, asyncAPI); err != nil {
		return nil, fmt.Errorf("register %s: %w", AsyncAPIFile, err)
	}

	return &Contracts{
		OpenAPI:  openAPI,
		AsyncAPI: asyncAPI,
		Root:     filepath.Dir(filepath.Dir(dir)),
		docs: map[string]map[string]any{
			OpenAPIFile:  openAPI,
			AsyncAPIFile: asyncAPI,
		},
		compiler: compiler,
	}, nil
}

// OASSchemaURL returns the URL under which the OpenAPI 3.1 meta-schema is
// registered; compile it to validate an OpenAPI document.
func (c *Contracts) OASSchemaURL() string { return oasSchemaURL }

// AsyncAPISchemaURL returns the URL under which the AsyncAPI 3.0 meta-schema is
// registered; compile it to validate an AsyncAPI document.
func (c *Contracts) AsyncAPISchemaURL() string { return asyncapiSchemaURL }

// Compiler exposes the shared compiler for meta-schema validation.
func (c *Contracts) Compiler() *jsonschema.Compiler { return c.compiler }

// Document returns the decoded document with the given file name.
func (c *Contracts) Document(file string) (map[string]any, error) {
	doc, ok := c.docs[file]
	if !ok {
		return nil, fmt.Errorf("unknown contract document %q", file)
	}
	return doc, nil
}

// Compile returns the schema at a JSON pointer inside one document. The pointer
// uses JSON Pointer syntax (for example "/components/schemas/Collector") and
// must not include a URI fragment marker.
func (c *Contracts) Compile(file, pointer string) (*jsonschema.Schema, error) {
	if _, ok := c.docs[file]; !ok {
		return nil, fmt.Errorf("unknown contract document %q", file)
	}
	fragment := (&url.URL{Fragment: pointer}).EscapedFragment()
	return c.compiler.Compile(contractBase + file + "#" + fragment)
}

// Pointer builds a JSON pointer from unescaped segments.
func Pointer(segments ...string) string {
	var b strings.Builder
	for _, segment := range segments {
		b.WriteByte('/')
		b.WriteString(strings.NewReplacer("~", "~0", "/", "~1").Replace(segment))
	}
	return b.String()
}

// Get follows a JSON pointer inside a decoded document.
func Get(doc any, pointer string) (any, error) {
	if pointer == "" {
		return doc, nil
	}
	if !strings.HasPrefix(pointer, "/") {
		return nil, fmt.Errorf("pointer %q must start with /", pointer)
	}
	node := doc
	for _, raw := range strings.Split(pointer[1:], "/") {
		segment := strings.NewReplacer("~1", "/", "~0", "~").Replace(raw)
		switch current := node.(type) {
		case map[string]any:
			next, ok := current[segment]
			if !ok {
				return nil, fmt.Errorf("pointer %q: missing %q", pointer, segment)
			}
			node = next
		case []any:
			var index int
			if _, err := fmt.Sscanf(segment, "%d", &index); err != nil ||
				index < 0 || index >= len(current) {
				return nil, fmt.Errorf("pointer %q: bad index %q", pointer, segment)
			}
			node = current[index]
		default:
			return nil, fmt.Errorf("pointer %q: cannot descend into %T", pointer, node)
		}
	}
	return node, nil
}

// Ref is one "$ref" found in a document.
type Ref struct {
	// Location is the JSON pointer of the object containing the $ref.
	Location string
	// Target is the raw $ref value.
	Target string
}

// Refs collects every "$ref" in a decoded document, in pointer order.
func Refs(doc any) []Ref {
	var out []Ref
	var walk func(node any, location string)
	walk = func(node any, location string) {
		switch current := node.(type) {
		case map[string]any:
			if target, ok := current["$ref"].(string); ok {
				out = append(out, Ref{Location: location, Target: target})
			}
			for key, child := range current {
				walk(child, location+Pointer(key))
			}
		case []any:
			for index, child := range current {
				walk(child, location+Pointer(fmt.Sprint(index)))
			}
		}
	}
	walk(doc, "")
	return out
}

// ResolveRef resolves a $ref written inside file, returning the target document
// name and the pointer within it. A bare "#/..." reference stays in file.
func (c *Contracts) ResolveRef(file, target string) (string, string, error) {
	targetFile, fragment, found := strings.Cut(target, "#")
	if !found {
		return "", "", fmt.Errorf("$ref %q has no fragment", target)
	}
	if targetFile == "" {
		targetFile = file
	}
	if _, ok := c.docs[targetFile]; !ok {
		return "", "", fmt.Errorf("$ref %q names unknown document %q", target, targetFile)
	}
	return targetFile, fragment, nil
}

// Deref resolves an object that is a local "#/..." $ref into the OpenAPI
// document. Any other object is returned unchanged.
func (c *Contracts) Deref(node map[string]any) (map[string]any, error) {
	target, ok := node["$ref"].(string)
	if !ok {
		return node, nil
	}
	file, fragment, err := c.ResolveRef(OpenAPIFile, target)
	if err != nil {
		return nil, err
	}
	if file != OpenAPIFile {
		return nil, fmt.Errorf("$ref %q leaves the OpenAPI document", target)
	}
	resolved, err := Get(c.OpenAPI, fragment)
	if err != nil {
		return nil, err
	}
	object, ok := resolved.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("$ref %q is not an object", target)
	}
	return object, nil
}

// Operation returns the location and decoded object of METHOD path, where
// method is lower-case and path is the literal OpenAPI key (for example
// "/api/v1/alerts/{id}/silence").
func (c *Contracts) Operation(method, path string) (string, map[string]any, error) {
	location := Pointer("paths", path, method)
	node, err := Get(c.OpenAPI, location)
	if err != nil {
		return "", nil, err
	}
	op, ok := node.(map[string]any)
	if !ok {
		return "", nil, fmt.Errorf("operation %s %s is not an object", method, path)
	}
	return location, op, nil
}

// ResponseLocation returns the pointer of the documented response for an
// operation, following a $ref to components/responses when present.
func (c *Contracts) ResponseLocation(method, path, status string) (string, map[string]any, error) {
	opLocation, _, err := c.Operation(method, path)
	if err != nil {
		return "", nil, err
	}
	location := opLocation + Pointer("responses", status)
	node, err := Get(c.OpenAPI, location)
	if err != nil {
		return "", nil, err
	}
	response, ok := node.(map[string]any)
	if !ok {
		return "", nil, fmt.Errorf("response %s %s %s is not an object", method, path, status)
	}
	if target, ok := response["$ref"].(string); ok {
		file, fragment, err := c.ResolveRef(OpenAPIFile, target)
		if err != nil {
			return "", nil, err
		}
		if file != OpenAPIFile {
			return "", nil, fmt.Errorf("response $ref %q leaves the OpenAPI document", target)
		}
		location = fragment
		node, err = Get(c.OpenAPI, location)
		if err != nil {
			return "", nil, err
		}
		response, ok = node.(map[string]any)
		if !ok {
			return "", nil, fmt.Errorf("referenced response %q is not an object", target)
		}
	}
	return location, response, nil
}

// findContractsDir walks up from the working directory to the repository's
// contracts/api directory, so tests work from any package directory.
func findContractsDir() (string, error) {
	dir, err := os.Getwd()
	if err != nil {
		return "", err
	}
	for {
		candidate := filepath.Join(dir, "contracts", "api")
		if _, err := os.Stat(filepath.Join(candidate, OpenAPIFile)); err == nil {
			return candidate, nil
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			return "", errors.New("contracts/api not found above the working directory")
		}
		dir = parent
	}
}

func readJSONFile(path string) (map[string]any, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return decodeObject(raw, path)
}

func readEmbedded(name string) (map[string]any, error) {
	raw, err := metaSchemas.ReadFile("testdata/" + name)
	if err != nil {
		return nil, err
	}
	return decodeObject(raw, name)
}

func decodeObject(raw []byte, name string) (map[string]any, error) {
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		return nil, fmt.Errorf("%s: %w", name, err)
	}
	return doc, nil
}

// bindingStub answers AsyncAPI binding-schema fetches with the true schema.
type bindingStub struct{}

func (bindingStub) Load(url string) (any, error) {
	if strings.HasPrefix(url, asyncapiBindings) {
		return true, nil
	}
	return nil, fmt.Errorf("unexpected remote schema %q", url)
}
