package main

import (
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"time"
)

// probeReadiness backs the container healthcheck. The runtime image is
// distroless (no shell, no wget), so the binary probes its own readiness
// endpoint and exits 0 only for a 2xx response.
func probeReadiness(url string) int {
	if err := checkReadiness(url, os.Getenv("SENTINEL_INGEST_TLS_CERT_FILE")); err != nil {
		fmt.Fprintf(os.Stderr, "readiness probe failed: %v\n", err)
		return 1
	}
	return 0
}

// checkReadiness verifies the served TLS certificate against the certificate
// file this process is configured to serve, rather than skipping verification.
// The probe therefore only succeeds when the listener on the URL is this
// server presenting its configured identity.
func checkReadiness(url, certFile string) error {
	if certFile == "" {
		return errors.New("SENTINEL_INGEST_TLS_CERT_FILE is not set")
	}
	certificatePEM, err := os.ReadFile(certFile)
	if err != nil {
		return errors.New("read configured TLS certificate")
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(certificatePEM) {
		return errors.New("configured TLS certificate is not PEM encoded")
	}
	client := &http.Client{
		Timeout: 3 * time.Second,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
			return http.ErrUseLastResponse
		},
		Transport: &http.Transport{
			TLSClientConfig: &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS12},
		},
	}
	response, err := client.Get(url)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	_, _ = io.Copy(io.Discard, response.Body)
	if response.StatusCode < 200 || response.StatusCode > 299 {
		return fmt.Errorf("readiness returned HTTP %d", response.StatusCode)
	}
	return nil
}
