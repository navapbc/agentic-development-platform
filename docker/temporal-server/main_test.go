package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/sts"
)

func TestTheLocalReviewerReadsItsKubeconfigOnceTheFileExists(t *testing.T) {
	var presented string
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		presented = r.Header.Get("Authorization")
		_ = json.NewEncoder(w).Encode(map[string]any{"status": map[string]any{"authenticated": true}})
	}))
	defer server.Close()
	ca := base64.StdEncoding.EncodeToString(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}))
	path := filepath.Join(t.TempDir(), "kubeconfig")
	reviewer := &kubeconfigReviewer{path: path}

	if _, err := reviewer.Review(context.Background(), "pod-token", "temporal"); err == nil {
		t.Fatal("a review succeeded before the kubeconfig existed")
	}
	kubeconfig := fmt.Sprintf(`apiVersion: v1
kind: Config
current-context: local
contexts:
  - name: local
    context: {cluster: local, user: token-review}
clusters:
  - name: local
    cluster: {server: %q, certificate-authority-data: %q, tls-server-name: example.com}
users:
  - name: token-review
    user: {token: reviewer-token}
`, server.URL, ca)
	if err := os.WriteFile(path, []byte(kubeconfig), 0o600); err != nil {
		t.Fatal(err)
	}
	status, err := reviewer.Review(context.Background(), "pod-token", "temporal")
	if err != nil {
		t.Fatal(err)
	}

	if !status.Authenticated || presented != "Bearer reviewer-token" {
		t.Fatalf("the review returned %+v and presented %q", status, presented)
	}
}

func TestTheEKSTokenNamesItsLifetimeAndTheCluster(t *testing.T) {
	cfg := aws.Config{
		Region:      "us-east-1",
		Credentials: credentials.NewStaticCredentialsProvider("AKIDEXAMPLE", "secret", "session"),
	}
	tokens := &eksTokens{cluster: "platform", presign: sts.NewPresignClient(sts.NewFromConfig(cfg))}

	token, err := tokens.token(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	raw, err := base64.RawURLEncoding.DecodeString(strings.TrimPrefix(token, eksTokenPrefix))
	if err != nil {
		t.Fatal(err)
	}
	signed, err := url.Parse(string(raw))
	if err != nil {
		t.Fatal(err)
	}
	query := signed.Query()
	if got := query.Get("X-Amz-Expires"); got != eksPresignExpiresSeconds {
		t.Fatalf("X-Amz-Expires is %q, not %s", got, eksPresignExpiresSeconds)
	}
	if !strings.Contains(query.Get("X-Amz-SignedHeaders"), eksClusterHeader) {
		t.Fatalf("the signed headers %q leave out %s", query.Get("X-Amz-SignedHeaders"), eksClusterHeader)
	}
}
