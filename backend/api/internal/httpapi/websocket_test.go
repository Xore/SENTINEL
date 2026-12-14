package httpapi

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Xore/analyseLaptop/backend/api/internal/auth"
	"github.com/gorilla/websocket"
)

const ticketPath = "/api/v1/ws/ticket"
const ticketBody = `{"site_id":"site-a"}`

type webSocketTickets struct {
	mu         sync.Mutex
	digest     [sha256.Size]byte
	ticketUser auth.Principal
	checked    auth.Principal
}

func (f *fakeRegistry) SaveWebSocketTicket(_ context.Context, digest [sha256.Size]byte, p auth.Principal, site string) (time.Time, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.authorized || f.authErr != nil || !slices.Contains(p.SiteIDs, site) {
		return time.Time{}, f.authErr
	}
	p.SiteIDs = []string{site}
	f.digest, f.ticketUser = digest, p
	return time.Now().UTC().Add(15 * time.Second), nil
}

func (f *fakeRegistry) TakeWebSocketTicket(_ context.Context, digest [sha256.Size]byte) (auth.Principal, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.digest != digest {
		return auth.Principal{}, f.authErr
	}
	p := f.ticketUser
	f.ticketUser = auth.Principal{}
	return p, f.authErr
}

func (f *fakeRegistry) AuthorizedSites(_ context.Context, p auth.Principal) ([]string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.checked = p
	if !f.authorized {
		return nil, f.authErr
	}
	return p.SiteIDs, f.authErr
}

func TestWebSocketBrowserAndBearerUpgrades(t *testing.T) {
	store := &fakeRegistry{authorized: true}
	handler := NewRouter(store, testValidator(t), nil, nil)
	server := httptest.NewServer(handler)
	defer server.Close()
	token := testToken(t, []string{"site-a", "site-b"})
	response := performRequestBody(handler, "POST", ticketPath, token, ticketBody)
	var result struct {
		Data struct {
			Ticket string `json:"ticket"`
		} `json:"data"`
	}
	if err := json.Unmarshal(response.Body.Bytes(), &result); err != nil || len(result.Data.Ticket) != 43 {
		t.Fatalf("ticket response failed, status=%d err=%v", response.Code, err)
	}
	ticket := result.Data.Ticket
	if store.digest != sha256.Sum256([]byte(ticket)) {
		t.Fatal("wrong stored digest")
	}
	browser := []string{siteProtocol, "ticket." + ticket}
	dial := func(protocols []string, bearer, query, origin string, want int) {
		t.Helper()
		headers := make(http.Header)
		if bearer != "" {
			headers.Set("Authorization", "Bearer "+bearer)
		}
		if origin != "" {
			headers.Set("Origin", origin)
		}
		dialer := websocket.Dialer{Subprotocols: protocols, HandshakeTimeout: 5 * time.Second}
		conn, resp, err := dialer.Dial("ws"+strings.TrimPrefix(server.URL, "http")+"/api/v1/ws"+query, headers)
		if conn != nil {
			defer conn.Close()
		}
		if resp == nil {
			t.Fatalf("no handshake response: %v", err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != want || (err == nil) != (want == 101) {
			t.Fatalf("handshake status=%d err=%v want=%d", resp.StatusCode, err, want)
		}
		if resp.Header.Get("Cache-Control") != "no-store" || resp.Header.Get("X-Request-ID") == "" {
			t.Fatal("missing response headers")
		}
		body, _ := io.ReadAll(resp.Body)
		visible := fmt.Sprint(resp.Header) + string(body)
		for _, secret := range []string{ticket, token, errTest.Error()} {
			if strings.Contains(visible, secret) {
				t.Fatal("credential or dependency details leaked")
			}
		}
		if want != 101 {
			if !strings.Contains(string(body), `"error":`) {
				t.Fatalf("missing error envelope: %s", body)
			}
			return
		}
		store.mu.Lock()
		defer store.mu.Unlock()
		wantSites := []string{"site-a", "site-b"}
		wantProtocol := ""
		if bearer == "" {
			wantSites = []string{"site-a"}
			wantProtocol = siteProtocol
		}
		if conn.Subprotocol() != wantProtocol || store.checked.UserID != "viewer-1" || !slices.Equal(store.checked.SiteIDs, wantSites) {
			t.Fatalf("unexpected protocol or user scope: %q %+v", conn.Subprotocol(), store.checked)
		}
	}
	dial(nil, "", "", "", 401)
	dial(nil, "invalid", "", "", 401)
	dial(browser, token, "", "", 401)
	dial(browser, "", "?site_id=site-b", "", 400)
	dial(nil, "", "?ticket="+ticket, "", 400)
	dial([]string{"ticket." + ticket}, "", "", "", 401)
	dial([]string{siteProtocol, "ticket." + ticket, "extra"}, "", "", "", 401)
	dial(browser, "", "", server.URL, 101)
	dial(browser, "", "", server.URL, 401)
	dial(nil, token, "", "", 101)
	dial(nil, token, "", "https://unrelated.invalid", 403)
}

func TestWebSocketRevalidatesUserAtUpgrade(t *testing.T) {
	for _, tc := range []struct {
		name    string
		enabled bool
		err     error
		want    int
	}{
		{"grant revoked", false, nil, 401},
		{"database unavailable", true, errTest, 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := &fakeRegistry{authorized: tc.enabled, authErr: tc.err}
			ticket := strings.Repeat("x", 43)
			store.digest = sha256.Sum256([]byte(ticket))
			store.ticketUser = auth.Principal{UserID: "viewer-1", SiteIDs: []string{"site-a"}, ExpiresAt: time.Now().Add(time.Hour)}
			handler := NewRouter(store, testValidator(t), nil, nil)
			req := httptest.NewRequest("GET", "/api/v1/ws", nil)
			req.Header.Set("Connection", "Upgrade")
			req.Header.Set("Upgrade", "websocket")
			req.Header.Set("Sec-WebSocket-Protocol", siteProtocol+", ticket."+ticket)
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, req)
			if response.Code != tc.want || strings.Contains(response.Body.String(), errTest.Error()) || strings.Contains(req.Header.Get("Sec-WebSocket-Protocol"), ticket) {
				t.Fatalf("status=%d body=%s", response.Code, response.Body)
			}
		})
	}
}

func TestTicketCannotOverridePrincipal(t *testing.T) {
	store := &fakeRegistry{authorized: true}
	handler := NewRouter(store, testValidator(t), nil, nil)
	token := testToken(t, []string{"site-a"})
	for _, tc := range []struct {
		body string
		want int
	}{
		{`{"site_id":"site-a","user_id":"admin"}`, 400},
		{`{"site_id":"site-a","role":"admin"}`, 400},
		{`{"site_id":"site-b"}`, 404},
	} {
		resp := performRequestBody(handler, "POST", ticketPath, token, tc.body)
		if resp.Code != tc.want || store.ticketUser.UserID != "" {
			t.Errorf("body=%s status=%d want=%d", tc.body, resp.Code, tc.want)
		}
	}
}
