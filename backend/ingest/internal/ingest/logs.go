package ingest

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"sync/atomic"

	"github.com/Xore/analyseLaptop/backend/ingest/internal/envelope"
	logs "go.opentelemetry.io/proto/otlp/collector/logs/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
)

var ErrEventConflict = errors.New("event ID already committed with different content")

// EventRegistry returns nil only after committing a new event or verifying
// an identical committed retry. Conflicting hashes must be audited first.
type EventRegistry interface {
	CollectorRegistry
	StoreEvent(context.Context, *envelope.Envelope, bool) error
}

type LogsService struct {
	logs.UnimplementedLogsServiceServer
	registry EventRegistry
	schemas  envelope.PayloadSchemas
	rejected atomic.Uint64
}

func NewLogsService(registry EventRegistry) (*LogsService, error) {
	if registry == nil {
		return nil, errors.New("event registry is required")
	}
	schemas, err := envelope.LoadPayloadSchemas()
	if err != nil {
		return nil, err
	}
	return &LogsService{registry: registry, schemas: schemas}, nil
}

func (s *LogsService) Metrics(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "text/plain; version=0.0.4")
	fmt.Fprintf(w, "# TYPE sentinel_event_validation_rejections_total counter\nsentinel_event_validation_rejections_total %d\n", s.rejected.Load())
}

func (s *LogsService) Export(ctx context.Context, req *logs.ExportLogsServiceRequest) (*logs.ExportLogsServiceResponse, error) {
	resources := req.GetResourceLogs()
	if len(resources) != 1 || len(resources[0].GetScopeLogs()) != 1 {
		s.rejected.Add(1)
		return nil, status.Error(codes.InvalidArgument, "expected one event resource and scope")
	}
	scope := resources[0].GetScopeLogs()[0]
	if scope.GetScope().GetName() != "sentinel.events" || len(scope.GetLogRecords()) != 1 {
		s.rejected.Add(1)
		return nil, status.Error(codes.InvalidArgument, "expected one sentinel.events record")
	}
	body := scope.GetLogRecords()[0].GetBody().GetStringValue()
	e, err := DecodeCollectorEnvelope(ctx, s.registry, []byte(body))
	if err != nil {
		if status.Code(err) == codes.InvalidArgument {
			s.rejected.Add(1)
		}
		return nil, err
	}
	known, err := s.schemas.Validate(e)
	if err != nil {
		s.rejected.Add(1)
		return nil, status.Error(codes.InvalidArgument, "invalid event payload")
	}
	err = s.registry.StoreEvent(ctx, e, !known)
	if errors.Is(err, ErrEventConflict) {
		s.rejected.Add(1)
		return nil, status.Error(codes.AlreadyExists, ErrEventConflict.Error())
	}
	if err != nil {
		return nil, status.Error(codes.Unavailable, "event storage unavailable")
	}
	if err := grpc.SetTrailer(ctx, metadata.Pairs("sentinel-event-id", e.EventID, "sentinel-content-sha256", e.ContentSHA256)); err != nil {
		return nil, status.Error(codes.Internal, "cannot acknowledge event")
	}
	return &logs.ExportLogsServiceResponse{}, nil
}
