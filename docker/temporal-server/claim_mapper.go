package main

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"net/http"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/golang-jwt/jwt/v4"
	"go.temporal.io/server/common/authorization"
)

// A caller presents one of three tokens as its bearer token, and the claim mapper names the
// verified workload behind it:
//
//   - A pod presents its projected service account token for the Temporal audience, which a
//     Kubernetes TokenReview verifies. A service account of a tenant-<t> or tenant-<t>-review
//     namespace that the account table admits yields tenant t, and one of the platform namespace
//     yields a platform workload.
//   - An ECS task or Lambda function of the platform presents an AWS outbound web identity token,
//     verified against the keys its issuer publishes, whose subject is one of the platform roles.
//   - A Compose service or workstation command of the local stack presents a token the local
//     issuer signs with LOCAL_IDENTITY_ISSUER_KEY, which only the local platform settings hold.
//
// A verified token's claims are kept until the token expires, so polls and heartbeats do not
// repeat the verification.

const (
	podUIDExtra              = "authentication.kubernetes.io/pod-uid"
	serviceAccountPrefix     = "system:serviceaccount:"
	platformKubernetesNS     = "agentic-dev-platform"
	reviewNamespaceSuffix    = "-review"
	localIssuer              = "agentic-dev-platform-local"
	tokenReviewPath          = "/apis/authentication.k8s.io/v1/tokenreviews"
	clockSkew                = 30 * time.Second
	jwksPath                 = "/.well-known/jwks.json"
	jwksMaxAge               = time.Hour
	jwksMinRefetch           = time.Minute
	cachePruneThreshold      = 4096
	tokenReviewTimeout       = 5 * time.Second
	webIdentityFetchDeadline = 5 * time.Second
)

var tenantName = regexp.MustCompile(`^[a-z][a-z0-9]{1,15}$`)

type ReviewedUser struct {
	Username string              `json:"username"`
	Extra    map[string][]string `json:"extra"`
}

type ReviewStatus struct {
	Authenticated bool         `json:"authenticated"`
	Audiences     []string     `json:"audiences"`
	User          ReviewedUser `json:"user"`
}

// TokenReviewer asks the Kubernetes API server to review a token for one audience.
type TokenReviewer interface {
	Review(ctx context.Context, token, audience string) (ReviewStatus, error)
}

// ServiceAccounts names the service accounts admitted from each kind of namespace.
type ServiceAccounts struct {
	Platform []string
	Worker   []string
	Review   []string
}

func DefaultServiceAccounts() ServiceAccounts {
	return ServiceAccounts{
		Platform: []string{"inbound-webhook", "deployment-validate", "coordination"},
		Worker:   []string{"activity-worker"},
		Review:   []string{"review-worker"},
	}
}

type ClaimMapperConfig struct {
	Audience       string
	Reviewer       TokenReviewer
	Accounts       ServiceAccounts
	LocalIssuerKey string
	WebIdentity    *WebIdentityVerifier
	Clock          func() time.Time
}

type cachedClaims struct {
	identity Identity
	expiry   time.Time
}

type ClaimMapper struct {
	audience       string
	reviewer       TokenReviewer
	accounts       ServiceAccounts
	localIssuerKey []byte
	webIdentity    *WebIdentityVerifier
	clock          func() time.Time

	mu    sync.Mutex
	cache map[[sha256.Size]byte]cachedClaims
}

func NewClaimMapper(cfg ClaimMapperConfig) *ClaimMapper {
	clock := cfg.Clock
	if clock == nil {
		clock = time.Now
	}
	return &ClaimMapper{
		audience:       cfg.Audience,
		reviewer:       cfg.Reviewer,
		accounts:       cfg.Accounts,
		localIssuerKey: []byte(cfg.LocalIssuerKey),
		webIdentity:    cfg.WebIdentity,
		clock:          clock,
		cache:          map[[sha256.Size]byte]cachedClaims{},
	}
}

func (m *ClaimMapper) AuthInfoRequired() bool {
	return true
}

func (m *ClaimMapper) GetClaims(info *authorization.AuthInfo) (*authorization.Claims, error) {
	token, ok := bearerToken(info.AuthToken)
	if !ok {
		return nil, errors.New("the call carries no bearer token")
	}
	key := sha256.Sum256([]byte(token))
	if identity, ok := m.cached(key); ok {
		return claimsFor(identity), nil
	}
	unverified, err := unverifiedClaims(token)
	if err != nil {
		return nil, err
	}
	identity, err := m.verify(token, unverified)
	if err != nil {
		return nil, err
	}
	if expiry, ok := expiryOf(unverified); ok {
		m.remember(key, cachedClaims{identity: identity, expiry: expiry})
	}
	return claimsFor(identity), nil
}

func (m *ClaimMapper) cached(key [sha256.Size]byte) (Identity, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	entry, ok := m.cache[key]
	if !ok {
		return Identity{}, false
	}
	if !m.clock().Before(entry.expiry) {
		delete(m.cache, key)
		return Identity{}, false
	}
	return entry.identity, true
}

func (m *ClaimMapper) remember(key [sha256.Size]byte, entry cachedClaims) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if len(m.cache) >= cachePruneThreshold {
		now := m.clock()
		for cachedKey, cachedEntry := range m.cache {
			if !now.Before(cachedEntry.expiry) {
				delete(m.cache, cachedKey)
			}
		}
	}
	m.cache[key] = entry
}

func (m *ClaimMapper) verify(token string, unverified jwt.MapClaims) (Identity, error) {
	issuer, _ := unverified["iss"].(string)
	switch {
	case issuer == localIssuer && len(m.localIssuerKey) > 0:
		return m.verifyLocalIssuer(token)
	case m.webIdentity != nil && issuer == m.webIdentity.issuer:
		return m.webIdentity.verify(token, m.audience)
	case m.reviewer != nil:
		return m.verifyServiceAccount(token)
	}
	return Identity{}, errors.New("no verifier admits the token's issuer")
}

func (m *ClaimMapper) verifyLocalIssuer(token string) (Identity, error) {
	parser := jwt.NewParser(jwt.WithValidMethods([]string{jwt.SigningMethodHS256.Alg()}), jwt.WithoutClaimsValidation())
	claims := jwt.MapClaims{}
	if _, err := parser.ParseWithClaims(token, claims, func(*jwt.Token) (any, error) {
		return m.localIssuerKey, nil
	}); err != nil {
		return Identity{}, fmt.Errorf("the local issuer token does not verify: %w", err)
	}
	if err := checkClaims(claims, localIssuer, m.audience, m.clock()); err != nil {
		return Identity{}, err
	}
	workload, _ := claims["sub"].(string)
	if workload == "" {
		return Identity{}, errors.New("the local issuer token names no workload")
	}
	return Identity{Workload: workload}, nil
}

func (m *ClaimMapper) verifyServiceAccount(token string) (Identity, error) {
	ctx, cancel := context.WithTimeout(context.Background(), tokenReviewTimeout)
	defer cancel()
	status, err := m.reviewer.Review(ctx, token, m.audience)
	if err != nil {
		return Identity{}, fmt.Errorf("the token could not be reviewed: %w", err)
	}
	if !status.Authenticated {
		return Identity{}, errors.New("the token is not authenticated")
	}
	if !slices.Contains(status.Audiences, m.audience) {
		return Identity{}, errors.New("the review does not carry the Temporal audience")
	}
	account, ok := strings.CutPrefix(status.User.Username, serviceAccountPrefix)
	if !ok {
		return Identity{}, errors.New("the caller is not a service account")
	}
	if podUIDs := status.User.Extra[podUIDExtra]; len(podUIDs) != 1 || podUIDs[0] == "" {
		return Identity{}, errors.New("the token is not bound to a pod")
	}
	namespace, name, _ := strings.Cut(account, ":")
	admitted, tenant, err := m.namespaceAccounts(namespace)
	if err != nil {
		return Identity{}, err
	}
	if !slices.Contains(admitted, name) {
		return Identity{}, errors.New("the service account is not one Temporal admits")
	}
	return Identity{Workload: name, Tenant: tenant}, nil
}

func (m *ClaimMapper) namespaceAccounts(namespace string) ([]string, string, error) {
	if namespace == platformKubernetesNS {
		return m.accounts.Platform, "", nil
	}
	tenant, ok := strings.CutPrefix(namespace, TenantNamespacePrefix)
	if !ok {
		return nil, "", errors.New("the caller's namespace is not a platform or tenant namespace")
	}
	accounts := m.accounts.Worker
	if reviewTenant, ok := strings.CutSuffix(tenant, reviewNamespaceSuffix); ok {
		tenant, accounts = reviewTenant, m.accounts.Review
	}
	if !tenantName.MatchString(tenant) || tenant == "default" {
		return nil, "", errors.New("the caller's namespace does not name a tenant")
	}
	return accounts, tenant, nil
}

func claimsFor(identity Identity) *authorization.Claims {
	if identity.Tenant == "" {
		return PlatformClaims(identity.Workload)
	}
	return TenantClaims(identity.Tenant, identity.Workload)
}

func bearerToken(header string) (string, bool) {
	scheme, token, ok := strings.Cut(strings.TrimSpace(header), " ")
	if !ok || !strings.EqualFold(scheme, "bearer") {
		return "", false
	}
	token = strings.TrimSpace(token)
	return token, token != ""
}

func unverifiedClaims(token string) (jwt.MapClaims, error) {
	claims := jwt.MapClaims{}
	if _, _, err := jwt.NewParser().ParseUnverified(token, claims); err != nil {
		return nil, errors.New("the token is not a JSON Web Token")
	}
	return claims, nil
}

func expiryOf(claims jwt.MapClaims) (time.Time, bool) {
	expiry, ok := claims["exp"].(float64)
	if !ok {
		return time.Time{}, false
	}
	return time.Unix(int64(expiry), 0), true
}

// checkClaims refuses a token from another issuer, for another audience, or past its expiry.
func checkClaims(claims jwt.MapClaims, issuer, audience string, now time.Time) error {
	if claims["iss"] != issuer {
		return errors.New("the token is from another issuer")
	}
	if !claims.VerifyAudience(audience, true) {
		return errors.New("the token is for another audience")
	}
	expiry, ok := expiryOf(claims)
	if !ok {
		return errors.New("the token has no expiry")
	}
	if !now.Before(expiry.Add(clockSkew)) {
		return errors.New("the token has expired")
	}
	return nil
}

// WebIdentityVerifier verifies an AWS outbound web identity token against the keys its issuer
// publishes. The keys are cached for an hour, and a token naming a key the cache lacks fetches
// them again at most once a minute, so made-up key IDs cannot drive a fetch per call.
type WebIdentityVerifier struct {
	issuer string
	roles  map[string]bool
	client *http.Client
	clock  func() time.Time

	mu        sync.Mutex
	keys      map[string]any
	fetchedAt time.Time
}

func NewWebIdentityVerifier(issuer string, roles []string, client *http.Client, clock func() time.Time) *WebIdentityVerifier {
	admitted := map[string]bool{}
	for _, role := range roles {
		admitted[role] = true
	}
	return &WebIdentityVerifier{
		issuer: strings.TrimRight(issuer, "/"),
		roles:  admitted,
		client: client,
		clock:  clock,
	}
}

func (v *WebIdentityVerifier) verify(token, audience string) (Identity, error) {
	parser := jwt.NewParser(
		jwt.WithValidMethods([]string{jwt.SigningMethodRS256.Alg(), jwt.SigningMethodES384.Alg()}),
		jwt.WithoutClaimsValidation(),
	)
	claims := jwt.MapClaims{}
	if _, err := parser.ParseWithClaims(token, claims, v.keyFor); err != nil {
		return Identity{}, fmt.Errorf("the web identity token does not verify: %w", err)
	}
	if err := checkClaims(claims, v.issuer, audience, v.clock()); err != nil {
		return Identity{}, err
	}
	role, _ := claims["sub"].(string)
	if !v.roles[role] {
		return Identity{}, errors.New("the token's role is not a platform role Temporal admits")
	}
	return Identity{Workload: role[strings.LastIndex(role, "/")+1:]}, nil
}

func (v *WebIdentityVerifier) keyFor(token *jwt.Token) (any, error) {
	kid, _ := token.Header["kid"].(string)
	if kid == "" {
		return nil, errors.New("the token names no signing key")
	}
	v.mu.Lock()
	defer v.mu.Unlock()
	now := v.clock()
	age := now.Sub(v.fetchedAt)
	_, known := v.keys[kid]
	if v.keys == nil || age >= jwksMaxAge || (!known && age >= jwksMinRefetch) {
		keys, err := v.fetch()
		if err != nil {
			return nil, err
		}
		v.keys, v.fetchedAt = keys, now
	}
	key, ok := v.keys[kid]
	if !ok {
		return nil, errors.New("the token's signing key is not one the issuer publishes")
	}
	switch key.(type) {
	case *rsa.PublicKey:
		if token.Method != jwt.SigningMethodRS256 {
			return nil, errors.New("the token's algorithm is not its signing key's")
		}
	case *ecdsa.PublicKey:
		if token.Method != jwt.SigningMethodES384 {
			return nil, errors.New("the token's algorithm is not its signing key's")
		}
	}
	return key, nil
}

type jsonWebKey struct {
	Kid string `json:"kid"`
	Kty string `json:"kty"`
	Use string `json:"use"`
	Alg string `json:"alg"`
	Crv string `json:"crv"`
	N   string `json:"n"`
	E   string `json:"e"`
	X   string `json:"x"`
	Y   string `json:"y"`
}

func (v *WebIdentityVerifier) fetch() (map[string]any, error) {
	ctx, cancel := context.WithTimeout(context.Background(), webIdentityFetchDeadline)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, v.issuer+jwksPath, nil)
	if err != nil {
		return nil, err
	}
	response, err := v.client.Do(request)
	if err != nil {
		return nil, fmt.Errorf("the issuer's keys could not be fetched: %w", err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("the issuer's keys could not be fetched: status %d", response.StatusCode)
	}
	var published struct {
		Keys []jsonWebKey `json:"keys"`
	}
	if err := json.NewDecoder(response.Body).Decode(&published); err != nil {
		return nil, fmt.Errorf("the issuer's key set does not decode: %w", err)
	}
	keys := map[string]any{}
	for _, jwk := range published.Keys {
		if key := publicKey(jwk); key != nil && jwk.Kid != "" {
			keys[jwk.Kid] = key
		}
	}
	return keys, nil
}

func publicKey(jwk jsonWebKey) any {
	if jwk.Use != "" && jwk.Use != "sig" {
		return nil
	}
	integer := func(value string) *big.Int {
		raw, err := base64.RawURLEncoding.DecodeString(value)
		if err != nil || len(raw) == 0 {
			return nil
		}
		return new(big.Int).SetBytes(raw)
	}
	switch {
	case jwk.Kty == "RSA" && (jwk.Alg == "" || jwk.Alg == "RS256"):
		n, e := integer(jwk.N), integer(jwk.E)
		if n == nil || e == nil || !e.IsInt64() {
			return nil
		}
		return &rsa.PublicKey{N: n, E: int(e.Int64())}
	case jwk.Kty == "EC" && jwk.Crv == "P-384" && (jwk.Alg == "" || jwk.Alg == "ES384"):
		x, y := integer(jwk.X), integer(jwk.Y)
		if x == nil || y == nil {
			return nil
		}
		return &ecdsa.PublicKey{Curve: elliptic.P384(), X: x, Y: y}
	}
	return nil
}

// HTTPTokenReviewer posts a TokenReview to the API server at Host through Client, which carries
// the reviewer's own credentials.
type HTTPTokenReviewer struct {
	Client *http.Client
	Host   string
}

func (r *HTTPTokenReviewer) Review(ctx context.Context, token, audience string) (ReviewStatus, error) {
	body, err := json.Marshal(map[string]any{
		"apiVersion": "authentication.k8s.io/v1",
		"kind":       "TokenReview",
		"spec":       map[string]any{"token": token, "audiences": []string{audience}},
	})
	if err != nil {
		return ReviewStatus{}, err
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(r.Host, "/")+tokenReviewPath, bytes.NewReader(body))
	if err != nil {
		return ReviewStatus{}, err
	}
	request.Header.Set("Content-Type", "application/json")
	response, err := r.Client.Do(request)
	if err != nil {
		return ReviewStatus{}, err
	}
	defer response.Body.Close()
	if response.StatusCode < 200 || response.StatusCode > 299 {
		return ReviewStatus{}, fmt.Errorf("the TokenReview request returned %d", response.StatusCode)
	}
	var review struct {
		Status *ReviewStatus `json:"status"`
	}
	if err := json.NewDecoder(response.Body).Decode(&review); err != nil || review.Status == nil {
		return ReviewStatus{}, errors.New("the TokenReview response has no status")
	}
	return *review.Status, nil
}
