package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestProbeReadiness(t *testing.T) {
	cases := []struct {
		name   string
		status int
		want   int
	}{
		{name: "ready", status: http.StatusNoContent, want: 0},
		{name: "not ready", status: http.StatusServiceUnavailable, want: 1},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewTLSServer(http.HandlerFunc(func(writer http.ResponseWriter, _ *http.Request) {
				writer.WriteHeader(tc.status)
			}))
			defer server.Close()

			if got := probeReadiness(server.URL + "/readyz"); got != tc.want {
				t.Fatalf("probeReadiness() = %d, want %d", got, tc.want)
			}
		})
	}
}

func TestProbeReadinessUnreachable(t *testing.T) {
	if got := probeReadiness("https://127.0.0.1:1/readyz"); got != 1 {
		t.Fatalf("probeReadiness() = %d, want 1", got)
	}
}
