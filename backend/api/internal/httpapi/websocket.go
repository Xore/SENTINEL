package httpapi

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"net/http"
	"regexp"
	"time"

	"github.com/Xore/analyseLaptop/backend/api/internal/auth"
	"github.com/gin-gonic/gin"
	"github.com/gorilla/websocket"
)

const siteProtocol = "sentinel.v1"

var ticketOffer = regexp.MustCompile(`^` + regexp.QuoteMeta(siteProtocol) + `, *ticket[.]([A-Za-z0-9_-]{43})$`)

func issueWebSocketTicket(store Registry) gin.HandlerFunc {
	return func(ctx *gin.Context) {
		p, ok := currentPrincipal(ctx)
		if !ok {
			return
		}
		var input struct {
			SiteID string `json:"site_id"`
		}
		if ctx.Request.URL.RawQuery != "" || decodeJSON(ctx, &input) != nil || !auth.ValidSiteID(input.SiteID) {
			writeError(ctx, http.StatusBadRequest, "invalid_request", "invalid ticket request")
			return
		}
		if !time.Now().Before(p.ExpiresAt) {
			writeError(ctx, http.StatusUnauthorized, "unauthorized", "authentication required")
			return
		}
		var secret [32]byte
		rand.Read(secret[:])
		ticket := base64.RawURLEncoding.EncodeToString(secret[:])
		expires, err := store.SaveWebSocketTicket(ctx.Request.Context(), sha256.Sum256([]byte(ticket)), p, input.SiteID)
		if err != nil {
			writeError(ctx, http.StatusServiceUnavailable, "unavailable", "service unavailable")
			return
		}
		if expires.IsZero() {
			writeError(ctx, http.StatusNotFound, "not_found", "resource not found")
			return
		}
		ctx.JSON(http.StatusOK, gin.H{"data": gin.H{"ticket": ticket, "expires_at": expires}})
	}
}

// Browser clients offer the stable protocol followed by a credential. Remove
// the credential before recovery logging, negotiation, or downstream handlers.
func webSocketPrincipal(r *http.Request, store Registry, validator *auth.Validator) (auth.Principal, error) {
	protocols := r.Header.Values("Sec-WebSocket-Protocol")
	r.Header.Del("Sec-WebSocket-Protocol")
	headers := r.Header.Values("Authorization")
	r.Header.Del("Authorization")
	if len(headers) == 1 && len(protocols) == 0 {
		p, err := validator.ValidateAuthorization(headers[0])
		if err != nil {
			return auth.Principal{}, nil
		}
		return p, nil
	}
	if len(headers) != 0 || len(protocols) != 1 {
		return auth.Principal{}, nil
	}
	offer := ticketOffer.FindStringSubmatch(protocols[0])
	if offer == nil {
		return auth.Principal{}, nil
	}
	ticket := offer[1]
	r.Header.Set("Sec-WebSocket-Protocol", siteProtocol)
	return store.TakeWebSocketTicket(r.Context(), sha256.Sum256([]byte(ticket)))
}

func authenticateWebSocket(store Registry, validator *auth.Validator) gin.HandlerFunc {
	return func(ctx *gin.Context) {
		if validator == nil {
			writeError(ctx, http.StatusServiceUnavailable, "unavailable", "service unavailable")
			ctx.Abort()
			return
		}
		if ctx.Request.URL.RawQuery != "" || !websocket.IsWebSocketUpgrade(ctx.Request) {
			writeError(ctx, http.StatusBadRequest, "invalid_request", "invalid WebSocket upgrade")
			ctx.Abort()
			return
		}
		p, err := webSocketPrincipal(ctx.Request, store, validator)
		if err == nil && p.UserID != "" && time.Now().Before(p.ExpiresAt) {
			p.SiteIDs, err = store.AuthorizedSites(ctx.Request.Context(), p)
		}
		if err != nil {
			writeError(ctx, http.StatusServiceUnavailable, "unavailable", "service unavailable")
			ctx.Abort()
			return
		}
		if p.UserID == "" || len(p.SiteIDs) == 0 || !time.Now().Before(p.ExpiresAt) {
			writeError(ctx, http.StatusUnauthorized, "unauthorized", "authentication required")
			ctx.Abort()
			return
		}
		ctx.Set(principalKey, p)
		ctx.Next()
	}
}

func upgradeWebSocket(ctx *gin.Context) {
	p, ok := currentPrincipal(ctx)
	if !ok {
		return
	}
	upgrader := websocket.Upgrader{
		HandshakeTimeout: 5 * time.Second,
		Subprotocols:     []string{siteProtocol},
		// Keep the default same-host Origin check and the API's error envelope.
		Error: func(_ http.ResponseWriter, _ *http.Request, status int, _ error) {
			switch status {
			case http.StatusBadRequest:
				writeError(ctx, status, "invalid_request", "invalid WebSocket upgrade")
			case http.StatusForbidden:
				writeError(ctx, status, "forbidden", "operation not permitted")
			default:
				writeError(ctx, http.StatusServiceUnavailable, "unavailable", "service unavailable")
			}
		},
	}
	conn, err := upgrader.Upgrade(ctx.Writer, ctx.Request, ctx.Writer.Header())
	if err != nil {
		return
	}
	defer conn.Close()
	// This channel is push-only. Process control frames until the parent JWT
	// expires or the client disconnects. No client data message is accepted.
	if err := conn.SetReadDeadline(p.ExpiresAt); err != nil {
		return
	}
	conn.SetReadLimit(1)
	if _, _, err := conn.NextReader(); err == nil {
		_ = conn.WriteControl(websocket.CloseMessage, websocket.FormatCloseMessage(
			websocket.ClosePolicyViolation, "push only"), time.Now().Add(time.Second))
	}
}
