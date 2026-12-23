package main

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"math/big"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v4"
	"go.temporal.io/server/common/authorization"
)

var now = time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)

type fakeReviewer struct {
	reviews  int
	status   ReviewStatus
	audience string
}

func (f *fakeReviewer) Review(_ context.Context, _ string, audience string) (ReviewStatus, error) {
	f.reviews++
	f.audience = audience
	return f.status, nil
}

func reviewed(username string) ReviewStatus {
	return ReviewStatus{
		Authenticated: true,
		Audiences:     []string{"temporal"},
		User: ReviewedUser{
			Username: username,
			Extra:    map[string][]string{podUIDExtra: {"pod-uid"}},
		},
	}
}

func projectedToken(expiry time.Time) string {
	encode := func(value any) string {
		raw, _ := json.Marshal(value)
		return base64.RawURLEncoding.EncodeToString(raw)
	}
	claims := map[string]any{"iss": "https://kubernetes.default.svc.cluster.local", "aud": []string{"temporal"}, "exp": expiry.Unix()}
	return encode(map[string]string{"alg": "RS256"}) + "." + encode(claims) + ".signature"
}

func bearer(token string) *authorization.AuthInfo {
	return &authorization.AuthInfo{AuthToken: "Bearer " + token}
}

func mapperWith(reviewer TokenReviewer, clock *time.Time) *ClaimMapper {
	return NewClaimMapper(ClaimMapperConfig{
		Audience: "temporal",
		Reviewer: reviewer,
		Accounts: DefaultServiceAccounts(),
		Clock:    func() time.Time { return *clock },
	})
}

func identityOf(t *testing.T, claims *authorization.Claims) Identity {
	t.Helper()
	identity, ok := claims.Extensions.(Identity)
	if !ok {
		t.Fatalf("the claims carry no identity: %+v", claims)
	}
	return identity
}

func TestASecondCallWithTheSameTokenWithinItsLifetimeMakesNoNewTokenReview(t *testing.T) {
	clock := now
	reviewer := &fakeReviewer{status: reviewed("system:serviceaccount:tenant-adp:activity-worker")}
	mapper := mapperWith(reviewer, &clock)
	token := projectedToken(now.Add(time.Hour))

	first, err := mapper.GetClaims(bearer(token))
	if err != nil {
		t.Fatal(err)
	}
	clock = now.Add(30 * time.Minute)
	second, err := mapper.GetClaims(bearer(token))
	if err != nil {
		t.Fatal(err)
	}

	if reviewer.reviews != 1 {
		t.Fatalf("the token was reviewed %d times", reviewer.reviews)
	}
	if reviewer.audience != "temporal" {
		t.Fatalf("the review asked for audience %q", reviewer.audience)
	}
	if identityOf(t, first) != (Identity{Workload: "activity-worker", Tenant: "adp"}) || identityOf(t, second) != identityOf(t, first) {
		t.Fatalf("the cached claims differ: %+v %+v", first, second)
	}
}

func TestATokenIsReviewedAgainOnceItsLifetimeEnds(t *testing.T) {
	clock := now
	reviewer := &fakeReviewer{status: reviewed("system:serviceaccount:tenant-adp:activity-worker")}
	mapper := mapperWith(reviewer, &clock)
	token := projectedToken(now.Add(10 * time.Minute))

	if _, err := mapper.GetClaims(bearer(token)); err != nil {
		t.Fatal(err)
	}
	clock = now.Add(11 * time.Minute)
	_, _ = mapper.GetClaims(bearer(token))

	if reviewer.reviews != 2 {
		t.Fatalf("the token was reviewed %d times", reviewer.reviews)
	}
}

func TestAReviewedServiceAccountMapsToItsTenantOrToThePlatform(t *testing.T) {
	cases := map[string]Identity{
		"system:serviceaccount:tenant-adp:activity-worker":           {Workload: "activity-worker", Tenant: "adp"},
		"system:serviceaccount:tenant-beta-review:review-worker":     {Workload: "review-worker", Tenant: "beta"},
		"system:serviceaccount:agentic-dev-platform:inbound-webhook": {Workload: "inbound-webhook"},
	}
	for username, want := range cases {
		clock := now
		mapper := mapperWith(&fakeReviewer{status: reviewed(username)}, &clock)
		claims, err := mapper.GetClaims(bearer(projectedToken(now.Add(time.Hour))))
		if err != nil {
			t.Fatalf("%s: %v", username, err)
		}
		if got := identityOf(t, claims); got != want {
			t.Errorf("%s mapped to %+v", username, got)
		}
		if want.Tenant == "" && claims.System != authorization.RoleAdmin {
			t.Errorf("%s did not map to a platform claim", username)
		}
	}
}

func TestAReviewTheServiceDoesNotAdmitIsRefused(t *testing.T) {
	unauthenticated := reviewed("system:serviceaccount:tenant-adp:activity-worker")
	unauthenticated.Authenticated = false
	otherAudience := reviewed("system:serviceaccount:tenant-adp:activity-worker")
	otherAudience.Audiences = []string{"slack-poster"}
	unbound := reviewed("system:serviceaccount:tenant-adp:activity-worker")
	unbound.User.Extra = nil
	cases := map[string]ReviewStatus{
		"unauthenticated":                          unauthenticated,
		"for another audience":                     otherAudience,
		"not bound to a pod":                       unbound,
		"a user":                                   reviewed("kubernetes-admin"),
		"another account of the tenant":            reviewed("system:serviceaccount:tenant-adp:mcp-gateway"),
		"a review account in its worker namespace": reviewed("system:serviceaccount:tenant-adp:review-worker"),
		"a namespace that is not a tenant":         reviewed("system:serviceaccount:kube-system:activity-worker"),
		"the reserved tenant name":                 reviewed("system:serviceaccount:tenant-default:activity-worker"),
		"a platform account it does not name":      reviewed("system:serviceaccount:agentic-dev-platform:litellm"),
	}
	for name, status := range cases {
		clock := now
		mapper := mapperWith(&fakeReviewer{status: status}, &clock)
		if claims, err := mapper.GetClaims(bearer(projectedToken(now.Add(time.Hour)))); err == nil {
			t.Errorf("%s: mapped to %+v", name, claims)
		}
	}
}

func TestACallWithoutABearerTokenIsRefused(t *testing.T) {
	clock := now
	mapper := mapperWith(&fakeReviewer{status: reviewed("system:serviceaccount:tenant-adp:activity-worker")}, &clock)
	for _, header := range []string{"", projectedToken(now.Add(time.Hour)), "Basic abc"} {
		if _, err := mapper.GetClaims(&authorization.AuthInfo{AuthToken: header}); err == nil {
			t.Errorf("the header %q was admitted", header)
		}
	}
}

func localIssuerToken(key string, claims map[string]any) string {
	encode := func(value any) string {
		raw, _ := json.Marshal(value)
		return base64.RawURLEncoding.EncodeToString(raw)
	}
	signingInput := encode(map[string]string{"alg": "HS256", "typ": "JWT"}) + "." + encode(claims)
	mac := hmac.New(sha256.New, []byte(key))
	mac.Write([]byte(signingInput))
	return signingInput + "." + base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

func TestALocalIssuerTokenMapsToItsPlatformWorkload(t *testing.T) {
	clock := now
	reviewer := &fakeReviewer{}
	mapper := NewClaimMapper(ClaimMapperConfig{
		Audience:       "temporal",
		Reviewer:       reviewer,
		Accounts:       DefaultServiceAccounts(),
		LocalIssuerKey: "local-key",
		Clock:          func() time.Time { return clock },
	})
	claims := map[string]any{"iss": localIssuer, "sub": "workflow-worker", "aud": "temporal", "iat": now.Unix(), "exp": now.Add(5 * time.Minute).Unix()}

	mapped, err := mapper.GetClaims(bearer(localIssuerToken("local-key", claims)))
	if err != nil {
		t.Fatal(err)
	}
	if identityOf(t, mapped) != (Identity{Workload: "workflow-worker"}) || mapped.System != authorization.RoleAdmin {
		t.Fatalf("the local issuer token mapped to %+v", mapped)
	}
	if _, err := mapper.GetClaims(bearer(localIssuerToken("other-key", claims))); err == nil {
		t.Fatal("a token signed with another key was admitted")
	}
	expired := map[string]any{"iss": localIssuer, "sub": "workflow-worker", "aud": "temporal", "exp": now.Add(-time.Hour).Unix()}
	if _, err := mapper.GetClaims(bearer(localIssuerToken("local-key", expired))); err == nil {
		t.Fatal("an expired token was admitted")
	}
	if reviewer.reviews != 0 {
		t.Fatal("a local issuer token was sent to the TokenReview API")
	}
}

func TestAnAwsWebIdentityTokenMapsToItsPlatformRole(t *testing.T) {
	key, err := rsa.GenerateKey(rand.Reader, 3072)
	if err != nil {
		t.Fatal(err)
	}
	jwks := map[string]any{"keys": []map[string]string{{
		"kty": "RSA", "kid": "key-1", "use": "sig", "alg": "RS256",
		"n": base64.RawURLEncoding.EncodeToString(key.N.Bytes()),
		"e": base64.RawURLEncoding.EncodeToString(big.NewInt(int64(key.E)).Bytes()),
	}}}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/.well-known/jwks.json" {
			http.NotFound(w, r)
			return
		}
		_ = json.NewEncoder(w).Encode(jwks)
	}))
	defer server.Close()
	issuer := server.URL
	role := "arn:aws:iam::111111111111:role/agentic-platform-workflow-worker"
	clock := now
	mapper := NewClaimMapper(ClaimMapperConfig{
		Audience:    "temporal",
		Accounts:    DefaultServiceAccounts(),
		WebIdentity: NewWebIdentityVerifier(issuer, []string{role}, server.Client(), func() time.Time { return clock }),
		Clock:       func() time.Time { return clock },
	})
	sign := func(subject string) string {
		token := jwt.NewWithClaims(jwt.SigningMethodRS256, jwt.MapClaims{
			"iss": issuer, "sub": subject, "aud": "temporal", "exp": now.Add(5 * time.Minute).Unix(),
		})
		token.Header["kid"] = "key-1"
		signed, err := token.SignedString(key)
		if err != nil {
			t.Fatal(err)
		}
		return signed
	}

	mapped, err := mapper.GetClaims(bearer(sign(role)))
	if err != nil {
		t.Fatal(err)
	}
	if identityOf(t, mapped) != (Identity{Workload: "agentic-platform-workflow-worker"}) || mapped.System != authorization.RoleAdmin {
		t.Fatalf("the web identity token mapped to %+v", mapped)
	}
	if _, err := mapper.GetClaims(bearer(sign("arn:aws:iam::111111111111:role/agentic-platform-tenant-adp-worker"))); err == nil {
		t.Fatal("a role the server does not name was admitted")
	}
}

func TestTheTokenReviewerAsksTheApiServerForTheAudience(t *testing.T) {
	var asked map[string]any
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/apis/authentication.k8s.io/v1/tokenreviews" {
			http.NotFound(w, r)
			return
		}
		_ = json.NewDecoder(r.Body).Decode(&asked)
		_ = json.NewEncoder(w).Encode(map[string]any{"status": map[string]any{
			"authenticated": true,
			"audiences":     []string{"temporal"},
			"user":          map[string]any{"username": "system:serviceaccount:tenant-adp:activity-worker", "extra": map[string][]string{podUIDExtra: {"uid"}}},
		}})
	}))
	defer server.Close()

	status, err := (&HTTPTokenReviewer{Client: server.Client(), Host: server.URL}).Review(context.Background(), "the-token", "temporal")
	if err != nil {
		t.Fatal(err)
	}
	if !status.Authenticated || status.User.Username != "system:serviceaccount:tenant-adp:activity-worker" {
		t.Fatalf("the review status read as %+v", status)
	}
	spec, _ := json.Marshal(asked["spec"])
	if !strings.Contains(string(spec), `"token":"the-token"`) || !strings.Contains(string(spec), `"audiences":["temporal"]`) {
		t.Fatalf("the review asked %s", spec)
	}
}
