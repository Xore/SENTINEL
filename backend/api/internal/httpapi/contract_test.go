package httpapi

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/Xore/analyseLaptop/backend/api/internal/alertops"
	"github.com/Xore/analyseLaptop/backend/api/internal/apicontract"
	"github.com/Xore/analyseLaptop/backend/api/internal/maintenance"
	"github.com/Xore/analyseLaptop/backend/api/internal/metricquery"
	"github.com/Xore/analyseLaptop/backend/api/internal/registry"
)

// The cases below drive the real router with the fakes from router_test.go and
// check every response against contracts/api/openapi-v1.json: the status must
// be documented for the operation, required headers must be present, the body
// must validate against the documented schema, and error codes must match the
// status. Request bodies sent by the cases must validate against the documented
// request schema. TestResponsesConformToOpenAPI also fails if any documented
// status has no case, so the contract cannot grow untested.

const (
	conformanceSite      = "site-a"
	conformanceWindowID  = "0190d6a4-3c1e-7b2a-9f00-5d6e7f8a9b0c"
	conformanceAlertID   = "0190d6a4-8d2f-7c10-a1b2-c3d4e5f60718"
	conformanceWindowURL = "/api/v1/maintenance-windows/" + conformanceWindowID + "/end"
)

type conformanceFixtures struct {
	registry *fakeRegistry
	metrics  *fakeMetrics
	maint    *fakeMaintenance
	alerts   *fakeAlerts
}

func newConformanceFixtures() *conformanceFixtures {
	return &conformanceFixtures{
		registry: &fakeRegistry{authorized: true},
		metrics:  &fakeMetrics{},
		maint:    &fakeMaintenance{},
		alerts:   &fakeAlerts{},
	}
}

func (f *conformanceFixtures) handler(t *testing.T) http.Handler {
	t.Helper()
	return NewRouter(f.registry, testValidator(t), f.metrics, f.maint, f.alerts)
}

type conformanceCase struct {
	name     string
	method   string
	target   string // concrete request target, including the query string
	template string // OpenAPI path key, for example /api/v1/alerts/{id}/silence
	role     string // "" sends no token; "bogus" sends a token with an unknown role
	body     string
	setup    func(*conformanceFixtures)
	status   int
}

func conformanceCases(t *testing.T) []conformanceCase {
	t.Helper()
	now := time.Now().UTC()
	t0 := time.Date(2026, 7, 28, 18, 0, 0, 0, time.UTC)
	t1 := t0.Add(2 * time.Hour)
	created := time.Date(2026, 7, 26, 10, 15, 0, 0, time.UTC)

	window := maintenance.Window{
		ID:        conformanceWindowID,
		SiteID:    conformanceSite,
		StartsAt:  t0,
		EndsAt:    t1,
		Reason:    "PLC firmware maintenance",
		State:     "scheduled",
		Version:   1,
		CreatedBy: "operator-1",
		CreatedAt: created,
	}
	endedAt := t1.Add(-time.Hour)
	endedBy := "operator-1"
	ended := window
	ended.State = "ended"
	ended.Version = 2
	ended.EndedAt = &endedAt
	ended.EndedBy = &endedBy

	fired := time.Date(2026, 7, 26, 10, 2, 0, 0, time.UTC)
	alert := alertops.Instance{
		ID:        conformanceAlertID,
		SiteID:    conformanceSite,
		DedupKey:  "collector-stale:dev-node-1",
		Severity:  "warning",
		Summary:   "Collector has not reported for five minutes",
		Source:    "backend-detector",
		State:     "active",
		FiredAt:   fired,
		Version:   1,
		CreatedBy: "detector",
		CreatedAt: fired,
	}
	acknowledgedAt := fired.Add(8 * time.Minute)
	acknowledgedBy := "operator-1"
	acknowledged := alert
	acknowledged.State = "acknowledged"
	acknowledged.Version = 2
	acknowledged.AcknowledgedAt = &acknowledgedAt
	acknowledged.AcknowledgedBy = &acknowledgedBy

	silenceUntil := now.Add(time.Hour)
	silenced := alert
	silenced.State = "silenced"
	silenced.Version = 2
	silenced.SilencedUntil = &silenceUntil
	silencedBy := "operator-1"
	silenceReason := "planned upstream maintenance"
	silenced.SilencedBy = &silencedBy
	silenced.SilenceReason = &silenceReason

	lastSeen := now.Add(-12 * time.Second).Truncate(time.Second)
	silenceSeconds := int64(12)
	certNotAfter := now.Add(89 * 24 * time.Hour).Truncate(time.Second)
	certDays := int64(89)
	collector := registry.Collector{
		SiteID:              conformanceSite,
		CollectorID:         "dev-node-1",
		State:               "active",
		LastSeen:            &lastSeen,
		SilenceSeconds:      &silenceSeconds,
		EnrolledAt:          lastSeen.Add(-time.Hour),
		CertificateNotAfter: &certNotAfter,
		CertExpiresInDays:   &certDays,
	}
	neverSeen := registry.Collector{
		SiteID:      conformanceSite,
		CollectorID: "dev-node-2",
		State:       "never_seen",
		EnrolledAt:  lastSeen.Add(-30 * time.Minute),
	}

	metricQuery := url.Values{
		"metric":  {"sentinel_collector_heartbeat_total"},
		"site_id": {conformanceSite},
		"start":   {now.Add(-time.Hour).Format(time.RFC3339)},
		"end":     {now.Format(time.RFC3339)},
		"step":    {"60"},
	}.Encode()
	matrix := metricquery.Result{
		ResultType: "matrix",
		Series: []metricquery.Series{{
			Metric: map[string]string{
				"__name__":     "sentinel_collector_heartbeat_total",
				"site_id":      conformanceSite,
				"collector_id": "dev-node-1",
			},
			Values: [][]json.RawMessage{{json.RawMessage("1785067200"), json.RawMessage(`"1"`)}},
		}},
	}

	createBody := `{"site_id":"site-a","starts_at":"2026-07-28T18:00:00Z","ends_at":"2026-07-28T20:00:00Z","reason":"PLC firmware maintenance"}`
	endBody := `{"expected_version":1}`
	ackBody := `{"expected_version":1}`
	silenceBody := `{"expected_version":1,"until":"` + silenceUntil.Format(time.RFC3339) +
		`","reason":"planned upstream maintenance"}`
	silencePastBody := `{"expected_version":1,"until":"` + now.Add(-time.Hour).Format(time.RFC3339) +
		`","reason":"planned upstream maintenance"}`

	setMaint := func(err error, listed []maintenance.Window) func(*conformanceFixtures) {
		return func(f *conformanceFixtures) {
			f.maint.err = err
			f.maint.listed = listed
			f.maint.created = window
			f.maint.ended = ended
		}
	}
	setAlerts := func(err error, listed []alertops.Instance) func(*conformanceFixtures) {
		return func(f *conformanceFixtures) {
			f.alerts.err = err
			f.alerts.listed = listed
			f.alerts.acknowledged = acknowledged
			f.alerts.silenced = silenced
		}
	}

	return []conformanceCase{
		// Health and readiness are unversioned and unauthenticated.
		{name: "healthz ok", method: "GET", target: "/healthz", template: "/healthz", status: 200},
		{name: "readyz ready", method: "GET", target: "/readyz", template: "/readyz", status: 200},
		{
			name: "readyz unavailable", method: "GET", target: "/readyz", template: "/readyz", status: 503,
			setup: func(f *conformanceFixtures) { f.registry.pingErr = errTest },
		},

		// WebSocket ticket.
		{
			name: "ticket issued", method: "POST", target: ticketPath, template: ticketPath,
			role: "viewer", body: ticketBody, status: 200,
		},
		{
			name: "ticket invalid site", method: "POST", target: ticketPath, template: ticketPath,
			role: "viewer", body: `{"site_id":"BAD"}`, status: 400,
		},
		{
			name: "ticket missing bearer", method: "POST", target: ticketPath, template: ticketPath,
			body: ticketBody, status: 401,
		},
		{
			name: "ticket denied", method: "POST", target: ticketPath, template: ticketPath,
			role: "viewer", body: ticketBody, status: 404,
			setup: func(f *conformanceFixtures) { f.registry.authorized = false },
		},
		{
			name: "ticket unavailable", method: "POST", target: ticketPath, template: ticketPath,
			role: "viewer", body: ticketBody, status: 503,
			setup: func(f *conformanceFixtures) { f.registry.authErr = errTest },
		},

		// Collectors.
		{
			name: "collectors list", method: "GET", target: "/api/v1/collectors",
			template: "/api/v1/collectors", role: "viewer", status: 200,
			setup: func(f *conformanceFixtures) {
				f.registry.collectors = []registry.Collector{collector, neverSeen}
			},
		},
		{
			name: "collectors empty list is an array", method: "GET", target: "/api/v1/collectors",
			template: "/api/v1/collectors", role: "viewer", status: 200,
			setup: func(f *conformanceFixtures) { f.registry.collectors = []registry.Collector{} },
		},
		{
			name: "collectors without token", method: "GET", target: "/api/v1/collectors",
			template: "/api/v1/collectors", status: 401,
		},
		{
			name: "collectors with unknown role claim", method: "GET", target: "/api/v1/collectors",
			template: "/api/v1/collectors", role: "bogus", status: 401,
		},
		{
			name: "collectors store unavailable", method: "GET", target: "/api/v1/collectors",
			template: "/api/v1/collectors", role: "viewer", status: 503,
			setup: func(f *conformanceFixtures) { f.registry.listErr = errTest },
		},

		// Metrics.
		{
			name: "metrics range matrix", method: "GET", target: "/api/v1/metrics/range?" + metricQuery,
			template: "/api/v1/metrics/range", role: "viewer", status: 200,
			setup: func(f *conformanceFixtures) { f.metrics.result = matrix },
		},
		{
			name: "metrics range missing parameters", method: "GET", target: "/api/v1/metrics/range",
			template: "/api/v1/metrics/range", role: "viewer", status: 400,
		},
		{
			name: "metrics range without token", method: "GET", target: "/api/v1/metrics/range?" + metricQuery,
			template: "/api/v1/metrics/range", status: 401,
		},
		{
			name: "metrics range for unauthorized site", method: "GET", target: "/api/v1/metrics/range?" + metricQuery,
			template: "/api/v1/metrics/range", role: "viewer", status: 404,
			setup: func(f *conformanceFixtures) { f.registry.authorized = false },
		},
		{
			name: "metrics range upstream failure", method: "GET", target: "/api/v1/metrics/range?" + metricQuery,
			template: "/api/v1/metrics/range", role: "viewer", status: 503,
			setup: func(f *conformanceFixtures) { f.metrics.err = errTest },
		},

		// Maintenance windows.
		{
			name: "maintenance list", method: "GET", target: "/api/v1/maintenance-windows?site_id=site-a",
			template: "/api/v1/maintenance-windows", role: "viewer", status: 200,
			setup: setMaint(nil, []maintenance.Window{window, ended}),
		},
		{
			name: "maintenance list empty", method: "GET", target: "/api/v1/maintenance-windows?site_id=site-a",
			template: "/api/v1/maintenance-windows", role: "viewer", status: 200,
			setup: setMaint(nil, []maintenance.Window{}),
		},
		{
			name: "maintenance list invalid state", method: "GET",
			target:   "/api/v1/maintenance-windows?site_id=site-a&state=bogus",
			template: "/api/v1/maintenance-windows", role: "viewer", status: 400,
		},
		{
			name: "maintenance list without token", method: "GET",
			target:   "/api/v1/maintenance-windows?site_id=site-a",
			template: "/api/v1/maintenance-windows", status: 401,
		},
		{
			name: "maintenance list store unavailable", method: "GET",
			target:   "/api/v1/maintenance-windows?site_id=site-a",
			template: "/api/v1/maintenance-windows", role: "viewer", status: 503,
			setup: setMaint(maintenance.ErrUnavailable, nil),
		},
		{
			name: "maintenance create", method: "POST", target: "/api/v1/maintenance-windows",
			template: "/api/v1/maintenance-windows", role: "operator", body: createBody, status: 201,
			setup: setMaint(nil, nil),
		},
		{
			name: "maintenance create by viewer", method: "POST", target: "/api/v1/maintenance-windows",
			template: "/api/v1/maintenance-windows", role: "viewer", body: createBody, status: 403,
		},
		{
			name: "maintenance create with unknown field", method: "POST", target: "/api/v1/maintenance-windows",
			template: "/api/v1/maintenance-windows", role: "operator",
			body: `{"site_id":"site-a","bogus":1}`, status: 400,
		},
		{
			name: "maintenance create without token", method: "POST", target: "/api/v1/maintenance-windows",
			template: "/api/v1/maintenance-windows", body: createBody, status: 401,
		},
		{
			name: "maintenance create overlaps", method: "POST", target: "/api/v1/maintenance-windows",
			template: "/api/v1/maintenance-windows", role: "operator", body: createBody, status: 409,
			setup: setMaint(maintenance.ErrConflict, nil),
		},
		{
			name: "maintenance create for unauthorized site", method: "POST", target: "/api/v1/maintenance-windows",
			template: "/api/v1/maintenance-windows", role: "operator", body: createBody, status: 404,
			setup: setMaint(maintenance.ErrNotFound, nil),
		},
		{
			name: "maintenance create store unavailable", method: "POST", target: "/api/v1/maintenance-windows",
			template: "/api/v1/maintenance-windows", role: "operator", body: createBody, status: 503,
			setup: setMaint(maintenance.ErrUnavailable, nil),
		},
		{
			name: "maintenance end", method: "POST", target: conformanceWindowURL,
			template: "/api/v1/maintenance-windows/{id}/end", role: "operator", body: endBody, status: 200,
			setup: setMaint(nil, nil),
		},
		{
			name: "maintenance end by viewer", method: "POST", target: conformanceWindowURL,
			template: "/api/v1/maintenance-windows/{id}/end", role: "viewer", body: endBody, status: 403,
		},
		{
			name: "maintenance end malformed id", method: "POST", target: "/api/v1/maintenance-windows/not-a-uuid/end",
			template: "/api/v1/maintenance-windows/{id}/end", role: "operator", body: endBody, status: 400,
			setup: setMaint(maintenance.ErrInvalid, nil),
		},
		{
			name: "maintenance end without token", method: "POST", target: conformanceWindowURL,
			template: "/api/v1/maintenance-windows/{id}/end", body: endBody, status: 401,
		},
		{
			name: "maintenance end stale version", method: "POST", target: conformanceWindowURL,
			template: "/api/v1/maintenance-windows/{id}/end", role: "operator", body: endBody, status: 409,
			setup: setMaint(maintenance.ErrConflict, nil),
		},
		{
			name: "maintenance end unknown window", method: "POST", target: conformanceWindowURL,
			template: "/api/v1/maintenance-windows/{id}/end", role: "operator", body: endBody, status: 404,
			setup: setMaint(maintenance.ErrNotFound, nil),
		},
		{
			name: "maintenance end store unavailable", method: "POST", target: conformanceWindowURL,
			template: "/api/v1/maintenance-windows/{id}/end", role: "operator", body: endBody, status: 503,
			setup: setMaint(maintenance.ErrUnavailable, nil),
		},

		// Alerts.
		{
			name: "alerts list", method: "GET", target: "/api/v1/alerts?site_id=site-a&severity=warning",
			template: "/api/v1/alerts", role: "viewer", status: 200,
			setup: setAlerts(nil, []alertops.Instance{alert, acknowledged}),
		},
		{
			name: "alerts list empty", method: "GET", target: "/api/v1/alerts?site_id=site-a",
			template: "/api/v1/alerts", role: "viewer", status: 200,
			setup: setAlerts(nil, []alertops.Instance{}),
		},
		{
			name: "alerts list invalid severity", method: "GET", target: "/api/v1/alerts?site_id=site-a&severity=page",
			template: "/api/v1/alerts", role: "viewer", status: 400,
		},
		{
			name: "alerts list without token", method: "GET", target: "/api/v1/alerts?site_id=site-a",
			template: "/api/v1/alerts", status: 401,
		},
		{
			name: "alerts list store unavailable", method: "GET", target: "/api/v1/alerts?site_id=site-a",
			template: "/api/v1/alerts", role: "viewer", status: 503,
			setup: setAlerts(alertops.ErrUnavailable, nil),
		},
		{
			name: "alert acknowledge", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/acknowledge",
			template: "/api/v1/alerts/{id}/acknowledge", role: "operator", body: ackBody, status: 200,
			setup: setAlerts(nil, nil),
		},
		{
			name: "alert acknowledge without version", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/acknowledge",
			template: "/api/v1/alerts/{id}/acknowledge", role: "operator", body: `{}`, status: 400,
		},
		{
			name: "alert acknowledge by viewer", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/acknowledge",
			template: "/api/v1/alerts/{id}/acknowledge", role: "viewer", body: ackBody, status: 403,
		},
		{
			name: "alert acknowledge without token", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/acknowledge",
			template: "/api/v1/alerts/{id}/acknowledge", body: ackBody, status: 401,
		},
		{
			name: "alert acknowledge unknown id", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/acknowledge",
			template: "/api/v1/alerts/{id}/acknowledge", role: "operator", body: ackBody, status: 404,
			setup: setAlerts(alertops.ErrNotFound, nil),
		},
		{
			name: "alert acknowledge stale version", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/acknowledge",
			template: "/api/v1/alerts/{id}/acknowledge", role: "operator", body: ackBody, status: 409,
			setup: setAlerts(alertops.ErrConflict, nil),
		},
		{
			name: "alert acknowledge store unavailable", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/acknowledge",
			template: "/api/v1/alerts/{id}/acknowledge", role: "operator", body: ackBody, status: 503,
			setup: setAlerts(alertops.ErrUnavailable, nil),
		},
		{
			name: "alert silence", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/silence",
			template: "/api/v1/alerts/{id}/silence", role: "operator", body: silenceBody, status: 200,
			setup: setAlerts(nil, nil),
		},
		{
			name: "alert silence in the past", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/silence",
			template: "/api/v1/alerts/{id}/silence", role: "operator", body: silencePastBody, status: 400,
		},
		{
			name: "alert silence by viewer", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/silence",
			template: "/api/v1/alerts/{id}/silence", role: "viewer", body: silenceBody, status: 403,
		},
		{
			name: "alert silence without token", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/silence",
			template: "/api/v1/alerts/{id}/silence", body: silenceBody, status: 401,
		},
		{
			name: "alert silence unknown id", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/silence",
			template: "/api/v1/alerts/{id}/silence", role: "operator", body: silenceBody, status: 404,
			setup: setAlerts(alertops.ErrNotFound, nil),
		},
		{
			name: "alert silence stale version", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/silence",
			template: "/api/v1/alerts/{id}/silence", role: "operator", body: silenceBody, status: 409,
			setup: setAlerts(alertops.ErrConflict, nil),
		},
		{
			name: "alert silence store unavailable", method: "POST", target: "/api/v1/alerts/" + conformanceAlertID + "/silence",
			template: "/api/v1/alerts/{id}/silence", role: "operator", body: silenceBody, status: 503,
			setup: setAlerts(alertops.ErrUnavailable, nil),
		},
	}
}

// errTest is a generic dependency failure; the router must never echo it.
var errTest = errString("dependency failure with internal detail")

type errString string

func (e errString) Error() string { return string(e) }

func TestResponsesConformToOpenAPI(t *testing.T) {
	contracts, err := apicontract.Load()
	if err != nil {
		t.Fatalf("load contracts: %v", err)
	}

	covered := map[string]bool{}
	for _, tc := range conformanceCases(t) {
		t.Run(tc.name, func(t *testing.T) {
			fixtures := newConformanceFixtures()
			if tc.setup != nil {
				tc.setup(fixtures)
			}
			handler := fixtures.handler(t)

			token := ""
			switch tc.role {
			case "":
			case "bogus":
				token = testRoleToken(t, []string{conformanceSite}, "bogus")
			default:
				token = testRoleToken(t, []string{conformanceSite}, tc.role)
			}

			if tc.body != "" && tc.status != http.StatusBadRequest {
				assertRequestMatchesSpec(t, contracts, tc)
			}

			response := performRequestBody(handler, tc.method, tc.target, token, tc.body)
			if response.Code != tc.status {
				t.Fatalf("status = %d, want %d; body: %s", response.Code, tc.status, response.Body)
			}
			assertResponseMatchesSpec(t, contracts, tc, response)
			covered[tc.method+" "+tc.template+" "+strconv.Itoa(tc.status)] = true
		})
	}

	documented := map[string]bool{}
	paths, _ := contracts.OpenAPI["paths"].(map[string]any)
	for path, rawItem := range paths {
		item, _ := rawItem.(map[string]any)
		for _, method := range []string{"get", "post"} {
			op, ok := item[method].(map[string]any)
			if !ok {
				continue
			}
			responses, _ := op["responses"].(map[string]any)
			for status := range responses {
				documented[strings.ToUpper(method)+" "+path+" "+status] = true
			}
		}
	}
	for key := range documented {
		if !covered[key] {
			t.Errorf("documented response %q has no conformance case", key)
		}
	}
	for key := range covered {
		if !documented[key] {
			t.Errorf("conformance case %q exercises a response the contract does not document", key)
		}
	}
}

func assertRequestMatchesSpec(t *testing.T, c *apicontract.Contracts, tc conformanceCase) {
	t.Helper()
	opLocation, _, err := c.Operation(strings.ToLower(tc.method), tc.template)
	if err != nil {
		t.Fatalf("operation %s %s is not documented: %v", tc.method, tc.template, err)
	}
	schema, err := c.Compile(apicontract.OpenAPIFile,
		opLocation+apicontract.Pointer("requestBody", "content", "application/json", "schema"))
	if err != nil {
		t.Fatalf("compile request schema: %v", err)
	}
	var body any
	if err := json.Unmarshal([]byte(tc.body), &body); err != nil {
		t.Fatalf("test request body is not JSON: %v", err)
	}
	if err := schema.Validate(body); err != nil {
		t.Errorf("test request body violates the documented request schema:\n%v", err)
	}
}

func assertResponseMatchesSpec(
	t *testing.T, c *apicontract.Contracts, tc conformanceCase, recorded *httptest.ResponseRecorder,
) {
	t.Helper()
	location, response, err := c.ResponseLocation(
		strings.ToLower(tc.method), tc.template, strconv.Itoa(tc.status),
	)
	if err != nil {
		t.Fatalf("status %d is not documented for %s %s: %v", tc.status, tc.method, tc.template, err)
	}

	headers, _ := response["headers"].(map[string]any)
	for name, raw := range headers {
		header, err := c.Deref(raw.(map[string]any))
		if err != nil {
			t.Fatalf("resolve header %s: %v", name, err)
		}
		got := recorded.Header().Get(name)
		if required, _ := header["required"].(bool); required && got == "" {
			t.Errorf("response is missing required header %s", name)
		}
		if schema, ok := header["schema"].(map[string]any); ok {
			if want, ok := schema["const"]; ok && got != want {
				t.Errorf("header %s = %q, want %v", name, got, want)
			}
		}
	}

	content, _ := response["content"].(map[string]any)
	if _, ok := content["application/json"]; !ok {
		return
	}
	var body any
	if err := json.Unmarshal(recorded.Body.Bytes(), &body); err != nil {
		t.Fatalf("response body is not JSON: %v; body: %s", err, recorded.Body)
	}
	schema, err := c.Compile(apicontract.OpenAPIFile,
		location+apicontract.Pointer("content", "application/json", "schema"))
	if err != nil {
		t.Fatalf("compile response schema: %v", err)
	}
	if err := schema.Validate(body); err != nil {
		t.Errorf("response does not match the documented schema:\n%v\nbody: %s", err, recorded.Body)
	}

	if tc.status >= 400 {
		envelope, _ := body.(map[string]any)["error"].(map[string]any)
		want := apicontract.ErrorCodes[tc.status]
		if envelope["code"] != want {
			t.Errorf("error code = %v, want %q for status %d", envelope["code"], want, tc.status)
		}
		if envelope["request_id"] != recorded.Header().Get("X-Request-ID") {
			t.Errorf("error request_id %v does not match X-Request-ID %q",
				envelope["request_id"], recorded.Header().Get("X-Request-ID"))
		}
		if strings.Contains(recorded.Body.String(), errTest.Error()) {
			t.Errorf("error body leaks internal detail: %s", recorded.Body)
		}
	}
}

func TestUnknownRouteAndMethodUseErrorEnvelope(t *testing.T) {
	handler := newConformanceFixtures().handler(t)
	tests := []struct {
		name, method, target, code string
		status                     int
	}{
		{name: "unknown route", method: http.MethodGet, target: "/api/v1/unknown", status: http.StatusNotFound, code: "not_found"},
		{name: "unsupported method", method: http.MethodPut, target: "/healthz", status: http.StatusMethodNotAllowed, code: "invalid_request"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			response := performRequestBody(handler, tc.method, tc.target, "", "")
			if response.Code != tc.status {
				t.Fatalf("status = %d, want %d; body: %s", response.Code, tc.status, response.Body)
			}
			if got := response.Header().Get("Content-Type"); !strings.HasPrefix(got, "application/json") {
				t.Fatalf("Content-Type = %q, want application/json", got)
			}
			var body struct {
				Error struct {
					Code      string `json:"code"`
					Message   string `json:"message"`
					RequestID string `json:"request_id"`
				} `json:"error"`
			}
			if err := json.Unmarshal(response.Body.Bytes(), &body); err != nil {
				t.Fatalf("decode error envelope: %v", err)
			}
			if body.Error.Code != tc.code || body.Error.Message == "" {
				t.Errorf("error = %+v, want code %q and non-empty message", body.Error, tc.code)
			}
			if body.Error.RequestID == "" || body.Error.RequestID != response.Header().Get("X-Request-ID") {
				t.Errorf("error request_id %q does not match X-Request-ID %q", body.Error.RequestID, response.Header().Get("X-Request-ID"))
			}
			if response.Header().Get("Cache-Control") != "no-store" {
				t.Errorf("Cache-Control = %q, want no-store", response.Header().Get("Cache-Control"))
			}
		})
	}
}
