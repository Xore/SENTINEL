package ingest

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

func TestDecodeCollectorEnvelope(t *testing.T) {
	fixture, err := os.ReadFile("../../../../docs/contracts/fixtures/event-envelope/valid/py-heartbeat-no-optional-fields.json")
	if err != nil {
		t.Fatal(err)
	}
	peer := collectorContext(t, "site-c", "probe-01")
	for _, tc := range []struct {
		name, site, collector, tenant string
		ctx                           context.Context
		registryErr                   error
		code                          codes.Code
		registryCalls                 int
	}{
		{"matching", "site-c", "probe-01", "", peer, nil, codes.OK, 1},
		{"spoofed tenant", "site-c", "probe-01", "other-tenant", peer, nil, codes.OK, 1},
		{"wrong site", "other-site", "probe-01", "", peer, nil, codes.PermissionDenied, 0},
		{"wrong collector", "site-c", "other-probe", "", peer, nil, codes.PermissionDenied, 0},
		{"site-only heartbeat", "site-c", "", "", peer, nil, codes.PermissionDenied, 0},
		{"missing site", "", "probe-01", "", peer, nil, codes.InvalidArgument, 0},
		{"missing certificate", "site-c", "probe-01", "", context.Background(), nil, codes.Unauthenticated, 0},
		{"revoked enrollment", "site-c", "probe-01", "spoof", peer, ErrCollectorUnauthorized, codes.PermissionDenied, 1},
		{"registry unavailable", "site-c", "probe-01", "spoof", peer, errors.New("db down"), codes.Unavailable, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var fields map[string]any
			if err := json.Unmarshal(fixture, &fields); err != nil {
				t.Fatal(err)
			}
			for field, value := range map[string]string{"site_id": tc.site, "collector_id": tc.collector, "tenant_id": tc.tenant} {
				if value == "" {
					delete(fields, field)
				} else {
					fields[field] = value
				}
			}
			body, err := json.Marshal(fields)
			if err != nil {
				t.Fatal(err)
			}
			registry := &recordingRegistry{err: tc.registryErr}
			event, err := DecodeCollectorEnvelope(tc.ctx, registry, body)
			if status.Code(err) != tc.code || registry.calls != tc.registryCalls {
				t.Fatalf("error %v, registry calls %d; want %v, %d", err, registry.calls, tc.code, tc.registryCalls)
			}
			if tc.code == codes.OK {
				if event.TenantID != "tenant-a" || event.SiteID != registry.id.SiteID || event.CollectorID != registry.id.CollectorID {
					t.Fatalf("event identity does not match enrollment")
				}
			} else if event != nil {
				t.Fatal("returned an unauthorized event")
			}
		})
	}
}
