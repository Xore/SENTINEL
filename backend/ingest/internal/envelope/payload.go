package envelope

import (
	"bytes"
	"embed"
	"strings"

	"github.com/santhosh-tekuri/jsonschema/v6"
)

//go:embed schemas/*.schema.json
var schemaFiles embed.FS

type PayloadSchemas map[string]*jsonschema.Schema

func LoadPayloadSchemas() (PayloadSchemas, error) {
	c := jsonschema.NewCompiler()
	c.AssertFormat()
	entries, err := schemaFiles.ReadDir("schemas")
	if err != nil {
		return nil, err
	}
	urls := map[string]string{}
	for _, entry := range entries {
		name := strings.TrimSuffix(entry.Name(), ".schema.json")
		data, err := schemaFiles.ReadFile("schemas/" + entry.Name())
		if err != nil {
			return nil, err
		}
		resource, err := jsonschema.UnmarshalJSON(bytes.NewReader(data))
		if err != nil {
			return nil, err
		}
		url := "https://sentinel.local/schemas/identifiers-v1.json"
		if name != "identifiers-v1" {
			url = "https://sentinel.local/schemas/event-payloads/v1/" + name + ".json"
			urls[name] = url
		}
		if err := c.AddResource(url, resource); err != nil {
			return nil, err
		}
	}
	schemas := PayloadSchemas{}
	for name, url := range urls {
		s, err := c.Compile(url)
		if err != nil {
			return nil, err
		}
		schemas[name] = s
	}
	return schemas, nil
}

func (schemas PayloadSchemas) Validate(e *Envelope) (known bool, err error) {
	schema, ok := schemas[e.EventType]
	if !ok {
		return false, nil
	}
	value, err := jsonschema.UnmarshalJSON(bytes.NewReader(e.Payload))
	if err != nil {
		return true, err
	}
	return true, schema.Validate(value)
}
