package main

import (
	"crypto/tls"
	"fmt"
	"io"
	"net/http"
	"os"
	"time"
)

// probeReadiness backs the container healthcheck. The runtime image is
// distroless (no shell, no wget), so the binary probes its own readiness
// endpoint and exits 0 only for a 2xx response. Certificate verification is
// skipped because the target is the listener of this same process on
// loopback; this is a liveness probe, not a trust decision.
func probeReadiness(url string) int {
	client := &http.Client{
		Timeout: 3 * time.Second,
		Transport: &http.Transport{
			TLSClientConfig: &tls.Config{InsecureSkipVerify: true}, //nolint:gosec // loopback self-probe
		},
	}
	response, err := client.Get(url)
	if err != nil {
		fmt.Fprintf(os.Stderr, "readiness probe failed: %v\n", err)
		return 1
	}
	defer response.Body.Close()
	_, _ = io.Copy(io.Discard, response.Body)
	if response.StatusCode < 200 || response.StatusCode > 299 {
		fmt.Fprintf(os.Stderr, "readiness probe returned HTTP %d\n", response.StatusCode)
		return 1
	}
	return 0
}
