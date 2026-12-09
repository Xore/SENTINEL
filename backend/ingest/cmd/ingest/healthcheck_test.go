package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// unrelatedCertificatePEM returns a certificate that no test server presents.
// httptest serves one shared built-in certificate, so a distinct one is needed
// to exercise a certificate mismatch.
func unrelatedCertificatePEM(t *testing.T) []byte {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("generate key: %v", err)
	}
	template := &x509.Certificate{
		SerialNumber: big.NewInt(1),
		Subject:      pkix.Name{CommonName: "unrelated"},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(time.Hour),
		IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatalf("create certificate: %v", err)
	}
	return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
}

func writeCertificate(t *testing.T, server *httptest.Server) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "server.crt")
	encoded := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw})
	if err := os.WriteFile(path, encoded, 0o600); err != nil {
		t.Fatalf("write certificate: %v", err)
	}
	return path
}

func newReadinessServer(status int) *httptest.Server {
	return httptest.NewTLSServer(http.HandlerFunc(func(writer http.ResponseWriter, _ *http.Request) {
		writer.WriteHeader(status)
	}))
}

func TestCheckReadiness(t *testing.T) {
	ready := newReadinessServer(http.StatusNoContent)
	defer ready.Close()
	notReady := newReadinessServer(http.StatusServiceUnavailable)
	defer notReady.Close()

	readyCert := writeCertificate(t, ready)
	otherCert := filepath.Join(t.TempDir(), "unrelated.crt")
	if err := os.WriteFile(otherCert, unrelatedCertificatePEM(t), 0o600); err != nil {
		t.Fatalf("write unrelated certificate: %v", err)
	}

	cases := []struct {
		name     string
		url      string
		certFile string
		wantErr  bool
	}{
		{name: "ready with configured certificate", url: ready.URL + "/readyz", certFile: readyCert},
		{name: "not ready", url: notReady.URL + "/readyz", certFile: readyCert, wantErr: true},
		{name: "certificate mismatch", url: ready.URL + "/readyz", certFile: otherCert, wantErr: true},
		{name: "no certificate configured", url: ready.URL + "/readyz", certFile: "", wantErr: true},
		{name: "missing certificate file", url: ready.URL + "/readyz", certFile: filepath.Join(t.TempDir(), "absent.crt"), wantErr: true},
		{name: "unreachable", url: "https://127.0.0.1:1/readyz", certFile: readyCert, wantErr: true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := checkReadiness(tc.url, tc.certFile)
			if (err != nil) != tc.wantErr {
				t.Fatalf("checkReadiness() error = %v, wantErr %t", err, tc.wantErr)
			}
		})
	}
}

func TestProbeReadinessRejectsRedirect(t *testing.T) {
	target := newReadinessServer(http.StatusOK)
	defer target.Close()
	redirect := httptest.NewTLSServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		http.Redirect(writer, request, target.URL+"/readyz", http.StatusFound)
	}))
	defer redirect.Close()

	t.Setenv("SENTINEL_INGEST_TLS_CERT_FILE", writeCertificate(t, redirect))
	if got := probeReadiness(redirect.URL + "/readyz"); got != 1 {
		t.Fatalf("probeReadiness() = %d, want 1 for redirect", got)
	}
}
