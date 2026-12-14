package ingest

import (
	"context"
	"encoding/json"
	"errors"
	"net/http/httptest"
	"os"
	"strings"
	"testing"

	"github.com/Xore/analyseLaptop/backend/ingest/internal/envelope"
	logs "go.opentelemetry.io/proto/otlp/collector/logs/v1"
	common "go.opentelemetry.io/proto/otlp/common/v1"
	logdata "go.opentelemetry.io/proto/otlp/logs/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
)

type eventStore struct {
	recordingRegistry
	event       *envelope.Envelope
	quarantined bool
	storeErr    error
}

func (s *eventStore) StoreEvent(_ context.Context, e *envelope.Envelope, q bool) error {
	s.event = e
	s.quarantined = q
	return s.storeErr
}

type trailerStream struct {
	grpc.ServerTransportStream
	trailer metadata.MD
}

func (s *trailerStream) SetTrailer(md metadata.MD) error { s.trailer = md; return nil }

func logsRequest(body string) *logs.ExportLogsServiceRequest {
	record := &logdata.LogRecord{Body: &common.AnyValue{Value: &common.AnyValue_StringValue{StringValue: body}}}
	scope := &logdata.ScopeLogs{
		Scope:      &common.InstrumentationScope{Name: "sentinel.events"},
		LogRecords: []*logdata.LogRecord{record},
	}
	return &logs.ExportLogsServiceRequest{ResourceLogs: []*logdata.ResourceLogs{{ScopeLogs: []*logdata.ScopeLogs{scope}}}}
}

func TestLogsRejectInvalidRequestShapes(t *testing.T) {
	fixture, err := os.ReadFile("../../../../docs/contracts/fixtures/event-envelope/valid/py-anomaly-detected.json")
	if err != nil {
		t.Fatal(err)
	}
	store := new(eventStore)
	s, err := NewLogsService(store)
	if err != nil {
		t.Fatal(err)
	}
	for name, modify := range map[string]func(*logs.ExportLogsServiceRequest){
		"empty": func(req *logs.ExportLogsServiceRequest) { req.ResourceLogs = nil },
		"multiple resources": func(req *logs.ExportLogsServiceRequest) {
			req.ResourceLogs = append(req.ResourceLogs, req.ResourceLogs[0])
		},
		"missing scope": func(req *logs.ExportLogsServiceRequest) { req.ResourceLogs[0].ScopeLogs = nil },
		"wrong scope":   func(req *logs.ExportLogsServiceRequest) { req.ResourceLogs[0].ScopeLogs[0].Scope.Name = "other" },
		"multiple records": func(req *logs.ExportLogsServiceRequest) {
			scope := req.ResourceLogs[0].ScopeLogs[0]
			scope.LogRecords = append(scope.LogRecords, scope.LogRecords[0])
		},
		"non-string body": func(req *logs.ExportLogsServiceRequest) {
			req.ResourceLogs[0].ScopeLogs[0].LogRecords[0].Body.Value = &common.AnyValue_IntValue{IntValue: 1}
		},
	} {
		t.Run(name, func(t *testing.T) {
			req := logsRequest(string(fixture))
			modify(req)
			before := s.rejected.Load()
			_, err := s.Export(collectorContext(t, "site-a", "collector-01"), req)
			if status.Code(err) != codes.InvalidArgument || store.event != nil || s.rejected.Load() != before+1 {
				t.Fatalf("invalid request was not rejected and counted once: %v", err)
			}
		})
	}
}

func TestLogsExport(t *testing.T) {
	fixture, err := os.ReadFile("../../../../docs/contracts/fixtures/event-envelope/valid/py-heartbeat-no-optional-fields.json")
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, typ           string
		storeErr            error
		code                codes.Code
		stored, quarantined bool
	}{
		{"known", "federation.heartbeat", nil, codes.OK, true, false},
		{"unknown", "custom.event", nil, codes.OK, true, true},
		{"invalid typed payload", "alert.changed", nil, codes.InvalidArgument, false, false},
		{"malformed", "", nil, codes.InvalidArgument, false, false},
		{"conflict", "federation.heartbeat", ErrEventConflict, codes.AlreadyExists, true, false},
		{"failed commit", "federation.heartbeat", errors.New("store failed"), codes.Unavailable, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var fields map[string]any
			if err := json.Unmarshal(fixture, &fields); err != nil {
				t.Fatal(err)
			}
			fields["collector_id"] = "probe-01"
			fields["tenant_id"] = "spoof"
			fields["event_type"] = tc.typ
			body, err := json.Marshal(fields)
			if err != nil {
				t.Fatal(err)
			}
			if tc.typ == "" {
				body = []byte("secret malformed input")
			}
			req := logsRequest(string(body))
			store := &eventStore{storeErr: tc.storeErr}
			s, err := NewLogsService(store)
			if err != nil {
				t.Fatal(err)
			}
			stream := new(trailerStream)
			ctx := grpc.NewContextWithServerTransportStream(collectorContext(t, "site-c", "probe-01"), stream)
			res, err := s.Export(ctx, req)
			if status.Code(err) != tc.code || (store.event != nil) != tc.stored || store.quarantined != tc.quarantined {
				t.Fatalf("code=%v stored=%t quarantined=%t", err, store.event != nil, store.quarantined)
			}
			if tc.stored && store.event.TenantID != "tenant-a" {
				t.Fatal("untrusted tenant")
			}
			if tc.code == codes.OK {
				if res == nil || res.PartialSuccess != nil {
					t.Fatal("missing full acknowledgement")
				}
				for key, want := range map[string]any{"sentinel-event-id": fields["event_id"], "sentinel-content-sha256": fields["content_sha256"]} {
					v := stream.trailer.Get(key)
					if len(v) != 1 || v[0] != want {
						t.Fatalf("wrong trailer %q", key)
					}
				}
			} else if res != nil || len(stream.trailer) != 0 || strings.Contains(err.Error(), "secret") {
				t.Fatalf("invalid rejection: %v", err)
			}
			counter := httptest.NewRecorder()
			s.Metrics(counter, nil)
			want := "0"
			if tc.code == codes.InvalidArgument || tc.code == codes.AlreadyExists {
				want = "1"
			}
			if !strings.HasSuffix(counter.Body.String(), " "+want+"\n") {
				t.Fatal(counter.Body.String())
			}
		})
	}
}
