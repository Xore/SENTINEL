package enrollment

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"errors"
	"math/big"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
)

type fakeRenewer struct {
	request RenewRequest
	calls   int
	err     error
}

func (f *fakeRenewer) Renew(_ context.Context, request RenewRequest) (Response, error) {
	f.calls++
	f.request = request
	return Response{CertificatePEM: "leaf", CACertificatePEM: "ca"}, f.err
}

const renewBody = `{"site_id":"site-a","collector_id":"node-1","csr_pem":"csr"}`

func TestRenewHandlerRequiresAVerifiedClientCertificate(t *testing.T) {
	service := &fakeRenewer{}
	handler := NewRenewHandler(service)

	plain := httptest.NewRequest(http.MethodPost, "/api/pki/renew", strings.NewReader(renewBody))
	recorder := httptest.NewRecorder()
	handler.ServeHTTP(recorder, plain)
	if recorder.Code != http.StatusUnauthorized {
		t.Fatalf("no TLS: status = %d, want 401", recorder.Code)
	}

	unverified := httptest.NewRequest(http.MethodPost, "/api/pki/renew", strings.NewReader(renewBody))
	unverified.TLS = &tls.ConnectionState{PeerCertificates: []*x509.Certificate{{}}}
	recorder = httptest.NewRecorder()
	handler.ServeHTTP(recorder, unverified)
	if recorder.Code != http.StatusUnauthorized {
		t.Fatalf("unverified peer: status = %d, want 401", recorder.Code)
	}
	if service.calls != 0 {
		t.Fatal("service was called without a verified certificate")
	}
}

func TestRenewHandlerPassesTheVerifiedLeaf(t *testing.T) {
	service := &fakeRenewer{}
	leaf := &x509.Certificate{SerialNumber: big.NewInt(42)}
	request := httptest.NewRequest(http.MethodPost, "/api/pki/renew", strings.NewReader(renewBody))
	request.TLS = &tls.ConnectionState{VerifiedChains: [][]*x509.Certificate{{leaf}}}
	recorder := httptest.NewRecorder()

	NewRenewHandler(service).ServeHTTP(recorder, request)

	if recorder.Code != http.StatusOK {
		t.Fatalf("status = %d; body=%s", recorder.Code, recorder.Body)
	}
	if service.request.Peer != leaf || service.request.SiteID != "site-a" ||
		service.request.CollectorID != "node-1" || service.request.CSRPEM != "csr" {
		t.Fatalf("service request = %#v", service.request)
	}
	if recorder.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("renewal response must not be cached")
	}
}

func TestRenewHandlerMapsSafeErrors(t *testing.T) {
	tests := map[string]struct {
		method string
		body   string
		err    error
		want   int
	}{
		"method":        {method: http.MethodGet, body: renewBody, want: http.StatusMethodNotAllowed},
		"unknown field": {method: http.MethodPost, body: `{"token":"x"}`, want: http.StatusBadRequest},
		"trailing json": {method: http.MethodPost, body: renewBody + "{}", want: http.StatusBadRequest},
		"rejected":      {method: http.MethodPost, body: renewBody, err: ErrRejected, want: http.StatusUnauthorized},
		"invalid":       {method: http.MethodPost, body: renewBody, err: ErrInvalidRequest, want: http.StatusUnprocessableEntity},
		"unavailable":   {method: http.MethodPost, body: renewBody, err: errors.New("db down"), want: http.StatusServiceUnavailable},
	}
	for name, test := range tests {
		t.Run(name, func(t *testing.T) {
			request := httptest.NewRequest(test.method, "/api/pki/renew", strings.NewReader(test.body))
			request.TLS = &tls.ConnectionState{
				VerifiedChains: [][]*x509.Certificate{{{SerialNumber: big.NewInt(1)}}},
			}
			recorder := httptest.NewRecorder()
			NewRenewHandler(&fakeRenewer{err: test.err}).ServeHTTP(recorder, request)
			if recorder.Code != test.want {
				t.Fatalf("status = %d, want %d", recorder.Code, test.want)
			}
			if strings.Contains(recorder.Body.String(), "db down") {
				t.Fatal("internal error text leaked to the client")
			}
		})
	}
}

// TestRenewOverRealTLS drives the handler through a real handshake with the
// listener's VerifyClientCertIfGiven policy: a collector-CA certificate
// reaches the service, no certificate is refused by the handler, and a
// certificate from another CA never completes the handshake.
func TestRenewOverRealTLS(t *testing.T) {
	collectorCA, collectorCAKey := testCA(t, "collector CA")
	otherCA, otherCAKey := testCA(t, "other CA")
	serverCA, serverCAKey := testCA(t, "server CA")

	service := &fakeRenewer{}
	server := httptest.NewUnstartedServer(NewRenewHandler(service))
	clientCAs := x509.NewCertPool()
	clientCAs.AddCert(collectorCA)
	server.TLS = &tls.Config{
		MinVersion:   tls.VersionTLS13,
		Certificates: []tls.Certificate{testLeaf(t, serverCA, serverCAKey, x509.ExtKeyUsageServerAuth)},
		ClientAuth:   tls.VerifyClientCertIfGiven,
		ClientCAs:    clientCAs,
	}
	server.StartTLS()
	defer server.Close()

	roots := x509.NewCertPool()
	roots.AddCert(serverCA)
	post := func(client tls.Certificate, present bool) (*http.Response, error) {
		config := &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS13}
		if present {
			// Always present it, even when its issuer is not among the
			// server's acceptable CAs, as a hostile client would.
			config.GetClientCertificate = func(*tls.CertificateRequestInfo) (*tls.Certificate, error) {
				return &client, nil
			}
		}
		httpClient := &http.Client{Transport: &http.Transport{TLSClientConfig: config}}
		return httpClient.Post(server.URL, "application/json", strings.NewReader(renewBody))
	}

	response, err := post(testLeaf(t, collectorCA, collectorCAKey, x509.ExtKeyUsageClientAuth), true)
	if err != nil {
		t.Fatalf("collector certificate: %v", err)
	}
	response.Body.Close()
	if response.StatusCode != http.StatusOK || service.calls != 1 {
		t.Fatalf("collector certificate: status=%d calls=%d", response.StatusCode, service.calls)
	}

	response, err = post(tls.Certificate{}, false)
	if err != nil {
		t.Fatalf("no certificate: %v", err)
	}
	response.Body.Close()
	if response.StatusCode != http.StatusUnauthorized {
		t.Fatalf("no certificate: status = %d, want 401", response.StatusCode)
	}

	if response, err := post(testLeaf(t, otherCA, otherCAKey, x509.ExtKeyUsageClientAuth), true); err == nil {
		response.Body.Close()
		t.Fatalf("foreign-CA certificate completed the request: %d", response.StatusCode)
	}
	if service.calls != 1 {
		t.Fatalf("service calls = %d, want 1", service.calls)
	}
}

func testCA(t *testing.T, name string) (*x509.Certificate, *ecdsa.PrivateKey) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	template := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: name},
		NotBefore:             now.Add(-time.Minute),
		NotAfter:              now.Add(time.Hour),
		IsCA:                  true,
		BasicConstraintsValid: true,
		KeyUsage:              x509.KeyUsageCertSign,
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, key.Public(), key)
	if err != nil {
		t.Fatal(err)
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	return cert, key
}

func testLeaf(
	t *testing.T,
	ca *x509.Certificate,
	caKey *ecdsa.PrivateKey,
	usage x509.ExtKeyUsage,
) tls.Certificate {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	uri, _ := url.Parse("spiffe://sentinel.local/sites/site-a/collectors/node-1")
	template := &x509.Certificate{
		SerialNumber: big.NewInt(time.Now().UnixNano()),
		Subject:      pkix.Name{CommonName: "node-1", OrganizationalUnit: []string{"site-a"}},
		NotBefore:    now.Add(-time.Minute),
		NotAfter:     now.Add(time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{usage},
		DNSNames:     []string{"127.0.0.1"},
		URIs:         []*url.URL{uri},
	}
	if usage == x509.ExtKeyUsageServerAuth {
		template.IPAddresses = append(template.IPAddresses, []byte{127, 0, 0, 1})
	}
	der, err := x509.CreateCertificate(rand.Reader, template, ca, key.Public(), caKey)
	if err != nil {
		t.Fatal(err)
	}
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}
}
