// Package transport constructs hardened network transports for ingest.
package transport

import (
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"os"
)

// ServerTLSConfig loads the server key pair and collector CA. Collector
// certificates are mandatory and verified during the TLS handshake.
func ServerTLSConfig(certFile, keyFile, clientCAFile string) (*tls.Config, error) {
	certificate, err := tls.LoadX509KeyPair(certFile, keyFile)
	if err != nil {
		return nil, fmt.Errorf("load ingest TLS key pair: %w", err)
	}
	clientCAs, err := loadClientCAs(clientCAFile)
	if err != nil {
		return nil, err
	}
	return &tls.Config{
		MinVersion:   tls.VersionTLS13,
		Certificates: []tls.Certificate{certificate},
		ClientAuth:   tls.RequireAndVerifyClientCert,
		ClientCAs:    clientCAs,
	}, nil
}

// PublicServerTLSConfig loads the HTTPS identity used by unauthenticated
// health checks, token-authenticated enrollment, and certificate-authenticated
// renewal. It requests but never requires a client certificate: collectors
// have none before enrollment, while renewal (ADR 0014) needs one. A
// certificate that is presented is verified against the collector CA, so a
// handler that sees `VerifiedChains` can trust it.
func PublicServerTLSConfig(certFile, keyFile, clientCAFile string) (*tls.Config, error) {
	certificate, err := tls.LoadX509KeyPair(certFile, keyFile)
	if err != nil {
		return nil, fmt.Errorf("load HTTPS TLS key pair: %w", err)
	}
	clientCAs, err := loadClientCAs(clientCAFile)
	if err != nil {
		return nil, err
	}
	return &tls.Config{
		MinVersion:   tls.VersionTLS13,
		Certificates: []tls.Certificate{certificate},
		ClientAuth:   tls.VerifyClientCertIfGiven,
		ClientCAs:    clientCAs,
	}, nil
}

func loadClientCAs(clientCAFile string) (*x509.CertPool, error) {
	caPEM, err := os.ReadFile(clientCAFile)
	if err != nil {
		return nil, fmt.Errorf("read collector CA: %w", err)
	}
	clientCAs := x509.NewCertPool()
	if !clientCAs.AppendCertsFromPEM(caPEM) {
		return nil, fmt.Errorf("collector CA file contains no valid certificates")
	}
	return clientCAs, nil
}
