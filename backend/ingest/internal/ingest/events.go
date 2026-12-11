package ingest

import (
	"context"

	"github.com/Xore/analyseLaptop/backend/ingest/internal/envelope"
	"github.com/Xore/analyseLaptop/backend/ingest/internal/identity"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// DecodeCollectorEnvelope validates an envelope from a collector on the site
// mTLS endpoint and binds its tenant to the enrolled site before returning it.
func DecodeCollectorEnvelope(ctx context.Context, registry CollectorRegistry, body []byte) (*envelope.Envelope, error) {
	id, err := identityFromContext(ctx)
	if err != nil {
		return nil, status.Error(codes.Unauthenticated, err.Error())
	}
	event, err := envelope.Decode(body)
	if err != nil {
		return nil, status.Error(codes.InvalidArgument, err.Error())
	}
	if identity.MatchesAttributes(id, event.SiteID, event.CollectorID) != nil {
		return nil, status.Error(codes.PermissionDenied, "event identity does not match collector certificate")
	}
	tenantID, err := authorizedTenant(ctx, registry, id)
	if err != nil {
		return nil, err
	}
	event.TenantID = tenantID
	return event, nil
}
