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
		{name: "ready", status: http.StatusOK, want: 0},
		{name: "not ready", status: http.StatusServiceUnavailable, want: 1},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, _ *http.Request) {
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
	if got := probeReadiness("http://127.0.0.1:1/readyz"); got != 1 {
		t.Fatalf("probeReadiness() = %d, want 1", got)
	}
}

func TestProbeReadinessRejectsRedirect(t *testing.T) {
	target := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, _ *http.Request) {
		writer.WriteHeader(http.StatusOK)
	}))
	defer target.Close()

	redirect := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		http.Redirect(writer, request, target.URL+"/readyz", http.StatusFound)
	}))
	defer redirect.Close()

	if got := probeReadiness(redirect.URL + "/readyz"); got != 1 {
		t.Fatalf("probeReadiness() = %d, want 1 for redirect", got)
	}
}
