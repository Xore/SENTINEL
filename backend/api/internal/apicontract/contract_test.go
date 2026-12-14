package apicontract

import (
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strconv"
	"strings"
	"testing"

	"github.com/Xore/analyseLaptop/backend/api/internal/metricquery"
)

// requiredResponses is the complete response set each operation must declare:
// its success status plus every error status docs/contracts/API.md assigns to
// it. Adding an operation to the OpenAPI document requires adding it here.
var requiredResponses = map[string][]string{
	"GET /healthz":                              {"200"},
	"GET /readyz":                               {"200", "503"},
	"POST /api/v1/ws/ticket":                    {"200", "400", "401", "404", "503"},
	"GET /api/v1/collectors":                    {"200", "401", "503"},
	"GET /api/v1/metrics/range":                 {"200", "400", "401", "404", "503"},
	"GET /api/v1/maintenance-windows":           {"200", "400", "401", "503"},
	"POST /api/v1/maintenance-windows":          {"201", "400", "401", "403", "404", "409", "503"},
	"POST /api/v1/maintenance-windows/{id}/end": {"200", "400", "401", "403", "404", "409", "503"},
	"GET /api/v1/alerts":                        {"200", "400", "401", "503"},
	"POST /api/v1/alerts/{id}/acknowledge":      {"200", "400", "401", "403", "404", "409", "503"},
	"POST /api/v1/alerts/{id}/silence":          {"200", "400", "401", "403", "404", "409", "503"},
}

var httpMethods = []string{"get", "put", "post", "delete", "options", "head", "patch", "trace"}

func loadContracts(t *testing.T) *Contracts {
	t.Helper()
	c, err := Load()
	if err != nil {
		t.Fatalf("load contracts: %v", err)
	}
	return c
}

// operations yields every "METHOD path" key in the OpenAPI document, with the
// operation object, in sorted order.
func operations(t *testing.T, c *Contracts) map[string]map[string]any {
	t.Helper()
	paths, ok := c.OpenAPI["paths"].(map[string]any)
	if !ok {
		t.Fatal("OpenAPI document has no paths object")
	}
	out := map[string]map[string]any{}
	for path, rawItem := range paths {
		item, ok := rawItem.(map[string]any)
		if !ok {
			t.Fatalf("path item %s is not an object", path)
		}
		for _, method := range httpMethods {
			raw, ok := item[method]
			if !ok {
				continue
			}
			op, ok := raw.(map[string]any)
			if !ok {
				t.Fatalf("%s %s is not an object", method, path)
			}
			out[strings.ToUpper(method)+" "+path] = op
		}
	}
	return out
}

func sortedKeys[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func TestDocumentsAreWellFormed(t *testing.T) {
	c := loadContracts(t)
	for _, tc := range []struct {
		name    string
		file    string
		metaURL string
	}{
		{"OpenAPI 3.1", OpenAPIFile, c.OASSchemaURL()},
		{"AsyncAPI 3.0", AsyncAPIFile, c.AsyncAPISchemaURL()},
	} {
		doc, err := c.Document(tc.file)
		if err != nil {
			t.Fatal(err)
		}
		meta, err := c.Compiler().Compile(tc.metaURL)
		if err != nil {
			t.Fatalf("compile %s meta-schema: %v", tc.name, err)
		}
		if err := meta.Validate(doc); err != nil {
			t.Errorf("%s is not a valid %s document:\n%v", tc.file, tc.name, err)
		}
	}
}

func TestRefsResolve(t *testing.T) {
	c := loadContracts(t)
	for _, file := range []string{OpenAPIFile, AsyncAPIFile} {
		doc, err := c.Document(file)
		if err != nil {
			t.Fatal(err)
		}
		refs := Refs(doc)
		if len(refs) == 0 {
			t.Fatalf("%s has no $ref; shared components are expected", file)
		}
		for _, ref := range refs {
			targetFile, fragment, err := c.ResolveRef(file, ref.Target)
			if err != nil {
				t.Errorf("%s %s: %v", file, ref.Location, err)
				continue
			}
			targetDoc, err := c.Document(targetFile)
			if err != nil {
				t.Errorf("%s %s: %v", file, ref.Location, err)
				continue
			}
			if _, err := Get(targetDoc, fragment); err != nil {
				t.Errorf("%s %s: $ref %q does not resolve: %v", file, ref.Location, ref.Target, err)
			}
		}
	}
}

func TestOperationsDeclareRequiredResponses(t *testing.T) {
	c := loadContracts(t)
	ops := operations(t, c)

	if got, want := sortedKeys(ops), sortedKeys(requiredResponses); !reflect.DeepEqual(got, want) {
		t.Fatalf("operations differ from the contract table:\n got: %v\nwant: %v", got, want)
	}
	for key, op := range ops {
		declared := []string{}
		responses, ok := op["responses"].(map[string]any)
		if !ok {
			t.Errorf("%s has no responses", key)
			continue
		}
		for status := range responses {
			declared = append(declared, status)
		}
		sort.Strings(declared)
		want := append([]string(nil), requiredResponses[key]...)
		sort.Strings(want)
		if !reflect.DeepEqual(declared, want) {
			t.Errorf("%s declares responses %v, contract requires %v", key, declared, want)
		}
	}
}

func TestEveryResponseCarriesEnvelopeHeadersAndErrorSchema(t *testing.T) {
	c := loadContracts(t)
	for key, codes := range requiredResponses {
		parts := strings.SplitN(key, " ", 2)
		for _, status := range codes {
			location, response, err := c.ResponseLocation(strings.ToLower(parts[0]), parts[1], status)
			if err != nil {
				t.Errorf("%s %s: %v", key, status, err)
				continue
			}
			headers, _ := response["headers"].(map[string]any)
			if _, ok := headers["X-Request-ID"]; !ok {
				t.Errorf("%s %s (%s) does not declare X-Request-ID", key, status, location)
			}
			noStore, ok := headers["Cache-Control"].(map[string]any)
			if !ok {
				t.Errorf("%s %s (%s) does not declare Cache-Control", key, status, location)
				continue
			}
			resolved, err := c.Deref(noStore)
			if err != nil {
				t.Fatal(err)
			}
			schema, _ := resolved["schema"].(map[string]any)
			if schema["const"] != "no-store" {
				t.Errorf("%s %s Cache-Control must be no-store, got %v", key, status, schema["const"])
			}
			if status[0] != '4' && status[0] != '5' {
				continue
			}
			content, _ := response["content"].(map[string]any)
			media, _ := content["application/json"].(map[string]any)
			mediaSchema, _ := media["schema"].(map[string]any)
			if mediaSchema["$ref"] != "#/components/schemas/ErrorResponse" {
				t.Errorf("%s %s must use the ErrorResponse envelope, got %v", key, status, mediaSchema)
			}
		}
	}
}

func TestErrorModelIsStable(t *testing.T) {
	c := loadContracts(t)
	enum, err := Get(c.OpenAPI, "/components/schemas/ErrorCode/enum")
	if err != nil {
		t.Fatal(err)
	}
	var codes []string
	for _, raw := range enum.([]any) {
		codes = append(codes, raw.(string))
	}
	want := []string{}
	for _, code := range ErrorCodes {
		want = append(want, code)
	}
	sort.Strings(codes)
	sort.Strings(want)
	if !reflect.DeepEqual(codes, want) {
		t.Fatalf("ErrorCode enum %v differs from documented codes %v", codes, want)
	}

	// Every error example must use the one code that API.md assigns to its status.
	checked := 0
	for key, codes := range requiredResponses {
		parts := strings.SplitN(key, " ", 2)
		for _, status := range codes {
			if status[0] != '4' && status[0] != '5' {
				continue
			}
			code := ErrorCodes[statusCode(t, status)]
			location, response, err := c.ResponseLocation(strings.ToLower(parts[0]), parts[1], status)
			if err != nil {
				t.Fatal(err)
			}
			content, _ := response["content"].(map[string]any)
			media, _ := content["application/json"].(map[string]any)
			examples, _ := media["examples"].(map[string]any)
			if len(examples) == 0 {
				t.Errorf("%s %s (%s) has no error example", key, status, location)
				continue
			}
			for name, raw := range examples {
				example, err := c.Deref(raw.(map[string]any))
				if err != nil {
					t.Fatal(err)
				}
				value, _ := example["value"].(map[string]any)
				errBody, _ := value["error"].(map[string]any)
				if errBody["code"] != code {
					t.Errorf("%s %s example %s uses code %v, want %q", key, status, name, errBody["code"], code)
				}
				checked++
			}
		}
	}
	if checked == 0 {
		t.Fatal("no error examples were checked")
	}
}

func statusCode(t *testing.T, status string) int {
	t.Helper()
	code := 0
	for _, r := range status {
		code = code*10 + int(r-'0')
	}
	if _, ok := ErrorCodes[code]; !ok {
		t.Fatalf("status %s has no documented error code", status)
	}
	return code
}

func TestPathsAreVersioned(t *testing.T) {
	c := loadContracts(t)
	unversioned := map[string]bool{"/healthz": true, "/readyz": true}
	paths, _ := c.OpenAPI["paths"].(map[string]any)
	for path := range paths {
		if unversioned[path] {
			continue
		}
		if !strings.HasPrefix(path, "/api/v1/") {
			t.Errorf("path %s is not under /api/v1/", path)
		}
	}
	channels, _ := c.AsyncAPI["channels"].(map[string]any)
	for name, raw := range channels {
		address, _ := raw.(map[string]any)["address"].(string)
		if !strings.HasPrefix(address, "/api/v1/") {
			t.Errorf("channel %s address %q is not under /api/v1/", name, address)
		}
	}
	servers, _ := c.AsyncAPI["servers"].(map[string]any)
	for name, raw := range servers {
		pathname, _ := raw.(map[string]any)["pathname"].(string)
		if !strings.HasPrefix(pathname, "/api/v1/") {
			t.Errorf("server %s pathname %q is not under /api/v1/", name, pathname)
		}
	}
	if !strings.Contains(c.OpenAPI["info"].(map[string]any)["version"].(string), "1.") {
		t.Error("OpenAPI info.version must track the v1 path prefix")
	}
}

func TestPushChannelHasNoClientMessages(t *testing.T) {
	c := loadContracts(t)
	ops, _ := c.AsyncAPI["operations"].(map[string]any)
	if len(ops) == 0 {
		t.Fatal("AsyncAPI document has no operations")
	}
	for name, raw := range ops {
		if action := raw.(map[string]any)["action"]; action != "send" {
			t.Errorf("operation %s has action %v; the site channel is server-to-client only", name, action)
		}
	}
	messages, _ := c.AsyncAPI["components"].(map[string]any)["messages"].(map[string]any)
	if len(messages) != 3 {
		t.Errorf("expected three site event messages, found %d", len(messages))
	}
}

func TestExamplesValidateAgainstSchemas(t *testing.T) {
	c := loadContracts(t)
	openAPIMedia := []string{}
	collectMediaLocations(c.OpenAPI, "", &openAPIMedia)
	checked := 0
	for _, location := range openAPIMedia {
		media, err := Get(c.OpenAPI, location)
		if err != nil {
			t.Fatal(err)
		}
		examples, _ := media.(map[string]any)["examples"].(map[string]any)
		if len(examples) == 0 {
			continue
		}
		schema, err := c.Compile(OpenAPIFile, location+"/schema")
		if err != nil {
			t.Errorf("compile schema at %s: %v", location, err)
			continue
		}
		for name, raw := range examples {
			example, err := c.Deref(raw.(map[string]any))
			if err != nil {
				t.Fatal(err)
			}
			if err := schema.Validate(example["value"]); err != nil {
				t.Errorf("OpenAPI example %s at %s does not match its schema:\n%v", name, location, err)
			}
			checked++
		}
	}

	messages, _ := c.AsyncAPI["components"].(map[string]any)["messages"].(map[string]any)
	for name := range messages {
		location := Pointer("components", "messages", name)
		message, _ := Get(c.AsyncAPI, location)
		examples, _ := message.(map[string]any)["examples"].([]any)
		if len(examples) == 0 {
			t.Errorf("AsyncAPI message %s has no example", name)
		}
		schema, err := c.Compile(AsyncAPIFile, location+"/payload")
		if err != nil {
			t.Errorf("compile payload of %s: %v", name, err)
			continue
		}
		for _, raw := range examples {
			example, _ := raw.(map[string]any)
			if err := schema.Validate(example["payload"]); err != nil {
				t.Errorf("AsyncAPI example for %s does not match its payload schema:\n%v", name, err)
			}
			checked++
		}
	}
	if checked < 10 {
		t.Fatalf("only %d examples were validated; the documents lost their examples", checked)
	}
}

// collectMediaLocations records the pointer of every media-type object under a
// "content" map, anywhere in the decoded document.
func collectMediaLocations(node any, location string, out *[]string) {
	switch current := node.(type) {
	case map[string]any:
		if content, ok := current["content"].(map[string]any); ok {
			for mediaType := range content {
				*out = append(*out, location+Pointer("content", mediaType))
			}
		}
		for key, child := range current {
			collectMediaLocations(child, location+Pointer(key), out)
		}
	case []any:
		for index, child := range current {
			collectMediaLocations(child, location+Pointer(strconv.Itoa(index)), out)
		}
	}
}

func TestMetricCatalogueMatchesSpec(t *testing.T) {
	c := loadContracts(t)
	enum, err := Get(c.OpenAPI, "/components/schemas/MetricName/enum")
	if err != nil {
		t.Fatal(err)
	}
	var specNames []string
	for _, raw := range enum.([]any) {
		specNames = append(specNames, raw.(string))
	}
	sort.Strings(specNames)
	catalogue := metricquery.QueryableMetrics()
	if !reflect.DeepEqual(specNames, catalogue) {
		t.Fatalf("OpenAPI metric enum drifted from the queryable catalogue:\nspec only: %v\ncode only: %v",
			difference(specNames, catalogue), difference(catalogue, specNames))
	}
}

func difference(a, b []string) []string {
	in := map[string]bool{}
	for _, s := range b {
		in[s] = true
	}
	var out []string
	for _, s := range a {
		if !in[s] {
			out = append(out, s)
		}
	}
	return out
}

func TestAPIDocAgreesWithSpecs(t *testing.T) {
	c := loadContracts(t)
	raw, err := os.ReadFile(filepath.Join(c.Root, "docs", "contracts", "API.md"))
	if err != nil {
		t.Fatal(err)
	}
	prose := string(raw)

	for _, file := range []string{OpenAPIFile, AsyncAPIFile} {
		if !strings.Contains(prose, "contracts/api/"+file) {
			t.Errorf("API.md does not reference contracts/api/%s as source of truth", file)
		}
	}
	for key := range operations(t, c) {
		if !strings.Contains(prose, "`"+key+"`") {
			t.Errorf("API.md does not document `%s`", key)
		}
	}
	channels, _ := c.AsyncAPI["channels"].(map[string]any)
	for name, rawChannel := range channels {
		channel := rawChannel.(map[string]any)
		address := channel["address"].(string)
		method, _ := channel["bindings"].(map[string]any)["ws"].(map[string]any)["method"].(string)
		if !strings.Contains(prose, "`"+method+" "+address+"`") {
			t.Errorf("API.md does not document the %s channel `%s %s`", name, method, address)
		}
	}
	messages, _ := c.AsyncAPI["components"].(map[string]any)["messages"].(map[string]any)
	for name := range messages {
		payload, err := Get(c.AsyncAPI, Pointer("components", "messages", name, "payload"))
		if err != nil {
			t.Fatal(err)
		}
		event := payload.(map[string]any)
		target, _ := event["$ref"].(string)
		eventSchema, err := Get(c.AsyncAPI, strings.TrimPrefix(target, "#"))
		if err != nil {
			t.Fatal(err)
		}
		eventType := eventSchema.(map[string]any)["properties"].(map[string]any)["type"].(map[string]any)["const"].(string)
		if !strings.Contains(prose, "`"+eventType+"`") {
			t.Errorf("API.md does not document event type `%s`", eventType)
		}
	}
	for _, code := range ErrorCodes {
		if !strings.Contains(prose, "`"+code+"`") {
			t.Errorf("API.md does not document error code `%s`", code)
		}
	}
}

func TestWebSocketHeadersRequireExactlyOneCredential(t *testing.T) {
	c := loadContracts(t)
	schema, err := c.Compile(AsyncAPIFile, Pointer("channels", "siteEvents", "bindings", "ws", "headers"))
	if err != nil {
		t.Fatal(err)
	}
	offer := "sentinel.v1, ticket." + strings.Repeat("a", 43)
	for _, tc := range []struct {
		headers map[string]any
		valid   bool
	}{
		{map[string]any{"Authorization": "Bearer jwt"}, true},
		{map[string]any{"Sec-WebSocket-Protocol": offer}, true},
		{map[string]any{"Authorization": "Bearer jwt", "Sec-WebSocket-Protocol": offer}, false},
		{map[string]any{"Sec-WebSocket-Protocol": "sentinel.v1, ticket.short"}, false},
		{map[string]any{}, false},
	} {
		if err := schema.Validate(tc.headers); (err == nil) != tc.valid {
			t.Errorf("headers %v valid=%t, want %t", tc.headers, err == nil, tc.valid)
		}
	}
}
