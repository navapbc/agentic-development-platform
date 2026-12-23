// Command temporal-server is the Temporal server with this platform's ClaimMapper and Authorizer.
// Its start command mirrors upstream cmd/server, and always installs both, so no configuration
// value turns authorization off.
package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path"
	"strings"
	"sync"
	"time"
	_ "time/tzdata"

	"github.com/aws/aws-sdk-go-v2/aws"
	awsconfig "github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/sts"
	smithyhttp "github.com/aws/smithy-go/transport/http"
	"github.com/urfave/cli/v2"
	"go.temporal.io/server/common/authorization"
	"go.temporal.io/server/common/build"
	"go.temporal.io/server/common/config"
	"go.temporal.io/server/common/debug"
	"go.temporal.io/server/common/dynamicconfig"
	"go.temporal.io/server/common/headers"
	"go.temporal.io/server/common/log"
	"go.temporal.io/server/common/log/tag"
	"go.temporal.io/server/common/persistence"
	persistenceClient "go.temporal.io/server/common/persistence/client"
	_ "go.temporal.io/server/common/persistence/sql/sqlplugin/postgresql"
	"go.temporal.io/server/temporal"
	"gopkg.in/yaml.v3"
)

const (
	envAudience          = "AGENTIC_AUTH_AUDIENCE"
	envKubeconfig        = "AGENTIC_AUTH_KUBECONFIG"
	envEKSCluster        = "AGENTIC_AUTH_EKS_CLUSTER"
	envEKSEndpoint       = "AGENTIC_AUTH_EKS_ENDPOINT"
	envEKSCAData         = "AGENTIC_AUTH_EKS_CA_DATA"
	envWebIdentityIssuer = "AGENTIC_AUTH_WEB_IDENTITY_ISSUER"
	envPlatformRoles     = "AGENTIC_AUTH_PLATFORM_ROLE_ARNS"
	envPlatformAccounts  = "AGENTIC_AUTH_PLATFORM_ACCOUNTS"
	envWorkerAccounts    = "AGENTIC_AUTH_WORKER_ACCOUNTS"
	envReviewAccounts    = "AGENTIC_AUTH_REVIEW_ACCOUNTS"
	envLocalIssuerKey    = "LOCAL_IDENTITY_ISSUER_KEY"
	envTaskQueue         = "TEMPORAL_TASK_QUEUE"
	envReviewTaskQueue   = "REVIEW_TASK_QUEUE"

	defaultAudience = "temporal"
	// The namespace registry of the server refreshes on the same interval, so a disable
	// reaches the authorizer as soon as it reaches the rest of the server.
	namespaceDataTTL = 10 * time.Second
	// EKS accepts a token for 15 minutes after its signing time.
	eksTokenLifetime = 10 * time.Minute
	eksClusterHeader = "x-k8s-aws-id"
	eksTokenPrefix   = "k8s-aws-v1."
	// The EKS authenticator refuses a presigned URL whose X-Amz-Expires is missing or 0, which
	// the SDK presigner writes unless the header names the lifetime.
	eksPresignExpiresHeader  = "X-Amz-Expires"
	eksPresignExpiresSeconds = "60"
)

func main() {
	app := buildCLI()
	_ = app.Run(os.Args)
}

func buildCLI() *cli.App {
	app := cli.NewApp()
	app.Name = "temporal"
	app.Usage = "Temporal server"
	app.Version = headers.ServerVersion
	app.ArgsUsage = " "
	app.Flags = []cli.Flag{
		&cli.StringFlag{Name: "root", Aliases: []string{"r"}, Value: ".", Usage: "root directory of execution environment (deprecated)", EnvVars: []string{config.EnvKeyRoot}},
		&cli.StringFlag{Name: "config", Aliases: []string{"c"}, Value: "config", Usage: "config dir path relative to root (deprecated)", EnvVars: []string{config.EnvKeyConfigDir}},
		&cli.StringFlag{Name: "env", Aliases: []string{"e"}, Value: "development", Usage: "runtime environment (deprecated)", EnvVars: []string{config.EnvKeyEnvironment}},
		&cli.StringFlag{Name: "zone", Aliases: []string{"az"}, Usage: "availability zone (deprecated)", EnvVars: []string{config.EnvKeyAvailabilityZone, config.EnvKeyAvailabilityZoneTypo}},
		&cli.StringFlag{Name: "config-file", Usage: "path to config file (absolute or relative to current working directory)", EnvVars: []string{config.EnvKeyConfigFile}},
	}
	app.Commands = []*cli.Command{
		{
			Name:      "validate-dynamic-config",
			Usage:     "Validate a dynamic config file[s] with known keys and types",
			ArgsUsage: "<file> ...",
			Action:    validateDynamicConfig,
		},
		{
			Name:      "render-config",
			Usage:     "Render server config template",
			ArgsUsage: " ",
			Action: func(c *cli.Context) error {
				cfg, err := config.Load(config.WithEnv(c.String("env")), config.WithConfigDir(c.String("config")), config.WithZone(c.String("zone")))
				if err != nil {
					return cli.Exit(fmt.Errorf("Unable to load configuration: %w", err), 1)
				}
				fmt.Println(cfg.String())
				return nil
			},
		},
		{
			Name:      "start",
			Usage:     "Start Temporal server",
			ArgsUsage: " ",
			Flags: []cli.Flag{
				&cli.StringSliceFlag{
					Name:    "service",
					Aliases: []string{"svc"},
					Value:   cli.NewStringSlice(temporal.DefaultServices...),
					Usage:   "service(s) to start",
					EnvVars: []string{"TEMPORAL_SERVICES"},
				},
			},
			Before: func(c *cli.Context) error {
				if c.Args().Len() > 0 {
					return cli.Exit("ERROR: start command doesn't support arguments. Use --service flag instead.", 1)
				}
				if c.IsSet("config-file") && (c.IsSet("config") || c.IsSet("env") || c.IsSet("zone") || c.IsSet("root")) {
					return cli.Exit("ERROR: can not use --config, --env, --zone, or --root with --config-file", 1)
				}
				return nil
			},
			Action: start,
		},
	}
	return app
}

func validateDynamicConfig(c *cli.Context) error {
	total := 0
	for _, fileName := range c.Args().Slice() {
		contents, err := os.ReadFile(fileName)
		if err != nil {
			return err
		}
		result := dynamicconfig.LoadYamlFile(contents)
		total += len(result.Errors)
		fmt.Println(fileName)
		for _, problem := range result.Errors {
			fmt.Printf("  error: %v\n", problem)
		}
		for _, problem := range result.Warnings {
			fmt.Printf("  warning: %v\n", problem)
		}
	}
	if total > 0 {
		return fmt.Errorf("%d total errors", total)
	}
	return nil
}

func loadConfig(c *cli.Context) (*config.Config, error) {
	switch {
	case c.IsSet("config-file"):
		return config.Load(config.WithConfigFile(c.String("config-file")))
	case c.IsSet("config") || c.IsSet("env") || c.IsSet("zone"):
		return config.Load(config.WithEnv(c.String("env")), config.WithConfigDir(path.Join(c.String("root"), c.String("config"))), config.WithZone(c.String("zone")))
	}
	return config.Load(config.WithEmbedded())
}

func start(c *cli.Context) error {
	cfg, err := loadConfig(c)
	if err != nil {
		return cli.Exit(fmt.Sprintf("Unable to load configuration: %v.", err), 1)
	}
	logger := log.NewZapLogger(log.BuildZapLogger(cfg.Log))
	logger.Info("Build info.",
		tag.Time("git-time", build.InfoData.GitTime),
		tag.String("git-revision", build.InfoData.GitRevision),
		tag.Bool("git-modified", build.InfoData.GitModified),
		tag.String("go-arch", build.InfoData.GoArch),
		tag.String("go-os", build.InfoData.GoOs),
		tag.String("go-version", build.InfoData.GoVersion),
		tag.Bool("cgo-enabled", build.InfoData.CgoEnabled),
		tag.String("server-version", headers.ServerVersion),
		tag.Bool("debug-mode", debug.Enabled),
	)

	claimMapper, err := claimMapperFromEnv(c.Context, logger)
	if err != nil {
		return cli.Exit(fmt.Sprintf("Unable to instantiate claim mapper: %v.", err), 1)
	}
	audienceMapper, err := authorization.GetAudienceMapperFromConfig(&cfg.Global.Authorization)
	if err != nil {
		return cli.Exit(fmt.Sprintf("Unable to instantiate audience mapper: %v.", err), 1)
	}
	namespaces := &metadataNamespaces{ttl: namespaceDataTTL, entries: map[string]namespaceEntry{}}
	authorizer := NewAuthorizer(TaskQueues{
		Run:    envOr(envTaskQueue, "agent-platform"),
		Review: envOr(envReviewTaskQueue, "agent-platform-review"),
	}, namespaces)

	s, err := temporal.NewServer(
		temporal.ForServices(c.StringSlice("service")),
		temporal.WithConfig(cfg),
		temporal.WithLogger(logger),
		temporal.InterruptOn(temporal.InterruptCh()),
		temporal.WithAuthorizer(authorizer),
		temporal.WithClaimMapper(func(*config.Config) authorization.ClaimMapper { return claimMapper }),
		temporal.WithAudienceGetter(func(*config.Config) authorization.JWTAudienceMapper { return audienceMapper }),
		temporal.WithPersistenceFactoryProvider(namespaces.factoryProvider),
	)
	if err != nil {
		return cli.Exit(fmt.Sprintf("Unable to create server. Error: %v.", err), 1)
	}
	if err := s.Start(); err != nil {
		return cli.Exit(fmt.Sprintf("Unable to start server. Error: %v", err), 1)
	}
	return cli.Exit("All services are stopped.", 0)
}

func envOr(name, fallback string) string {
	if value := strings.TrimSpace(os.Getenv(name)); value != "" {
		return value
	}
	return fallback
}

func envList(name string, fallback []string) []string {
	value := strings.TrimSpace(os.Getenv(name))
	if value == "" {
		return fallback
	}
	var items []string
	for _, item := range strings.Split(value, ",") {
		if item = strings.TrimSpace(item); item != "" {
			items = append(items, item)
		}
	}
	return items
}

func claimMapperFromEnv(ctx context.Context, logger log.Logger) (*ClaimMapper, error) {
	defaults := DefaultServiceAccounts()
	cfg := ClaimMapperConfig{
		Audience: envOr(envAudience, defaultAudience),
		Accounts: ServiceAccounts{
			Platform: envList(envPlatformAccounts, defaults.Platform),
			Worker:   envList(envWorkerAccounts, defaults.Worker),
			Review:   envList(envReviewAccounts, defaults.Review),
		},
		LocalIssuerKey: os.Getenv(envLocalIssuerKey),
	}
	reviewer, err := tokenReviewerFromEnv(ctx)
	if err != nil {
		return nil, err
	}
	cfg.Reviewer = reviewer
	if issuer := os.Getenv(envWebIdentityIssuer); issuer != "" {
		cfg.WebIdentity = NewWebIdentityVerifier(issuer, envList(envPlatformRoles, nil), &http.Client{Timeout: webIdentityFetchDeadline}, time.Now)
	}
	if cfg.Reviewer == nil {
		logger.Warn("No TokenReview credentials are configured, so every service account token is refused.")
	}
	return NewClaimMapper(cfg), nil
}

func tokenReviewerFromEnv(ctx context.Context) (TokenReviewer, error) {
	if kubeconfig := os.Getenv(envKubeconfig); kubeconfig != "" {
		return &kubeconfigReviewer{path: kubeconfig}, nil
	}
	if cluster := os.Getenv(envEKSCluster); cluster != "" {
		return eksTokenReviewer(ctx, cluster, os.Getenv(envEKSEndpoint), os.Getenv(envEKSCAData))
	}
	return nil, nil
}

type kubeconfigFile struct {
	CurrentContext string `yaml:"current-context"`
	Contexts       []struct {
		Name    string `yaml:"name"`
		Context struct {
			Cluster string `yaml:"cluster"`
			User    string `yaml:"user"`
		} `yaml:"context"`
	} `yaml:"contexts"`
	Clusters []struct {
		Name    string `yaml:"name"`
		Cluster struct {
			Server                   string `yaml:"server"`
			CertificateAuthorityData string `yaml:"certificate-authority-data"`
			TLSServerName            string `yaml:"tls-server-name"`
		} `yaml:"cluster"`
	} `yaml:"clusters"`
	Users []struct {
		Name string `yaml:"name"`
		User struct {
			Token string `yaml:"token"`
		} `yaml:"user"`
	} `yaml:"users"`
}

// kubeconfigReviewer reviews tokens with the cluster a kubeconfig names, such as the local
// stack's, whose service account may only create tokenreviews. The local stack starts Temporal
// before the cluster holds that account, so the kubeconfig is read at the first review that finds
// it, and every review before then is refused.
type kubeconfigReviewer struct {
	path string

	mu     sync.Mutex
	loaded *HTTPTokenReviewer
}

func (k *kubeconfigReviewer) Review(ctx context.Context, token, audience string) (ReviewStatus, error) {
	k.mu.Lock()
	if k.loaded == nil {
		loaded, err := kubeconfigTokenReviewer(k.path)
		if err != nil {
			k.mu.Unlock()
			return ReviewStatus{}, err
		}
		k.loaded = loaded
	}
	reviewer := k.loaded
	k.mu.Unlock()
	return reviewer.Review(ctx, token, audience)
}

// kubeconfigTokenReviewer reads a kubeconfig whose current context names a server, its CA, and a
// bearer token.
func kubeconfigTokenReviewer(file string) (*HTTPTokenReviewer, error) {
	raw, err := os.ReadFile(file)
	if err != nil {
		return nil, err
	}
	var kubeconfig kubeconfigFile
	if err := yaml.Unmarshal(raw, &kubeconfig); err != nil {
		return nil, fmt.Errorf("%s is not a kubeconfig: %w", file, err)
	}
	var clusterName, userName string
	for _, named := range kubeconfig.Contexts {
		if named.Name == kubeconfig.CurrentContext {
			clusterName, userName = named.Context.Cluster, named.Context.User
		}
	}
	var server, caData, serverName, token string
	for _, named := range kubeconfig.Clusters {
		if named.Name == clusterName {
			server, caData, serverName = named.Cluster.Server, named.Cluster.CertificateAuthorityData, named.Cluster.TLSServerName
		}
	}
	for _, named := range kubeconfig.Users {
		if named.Name == userName {
			token = named.User.Token
		}
	}
	if server == "" || caData == "" || token == "" {
		return nil, fmt.Errorf("the current context of %s needs a server, certificate-authority-data, and a token", file)
	}
	transport, err := caTransport(caData, serverName)
	if err != nil {
		return nil, err
	}
	return &HTTPTokenReviewer{
		Client: &http.Client{Timeout: tokenReviewTimeout, Transport: &bearerTransport{base: transport, token: func(context.Context) (string, error) { return token, nil }}},
		Host:   server,
	}, nil
}

// eksTokenReviewer reviews tokens with the EKS cluster's API, authenticating as this task's IAM
// role, whose access entry is bound only to creating tokenreviews.
func eksTokenReviewer(ctx context.Context, cluster, endpoint, caData string) (TokenReviewer, error) {
	if endpoint == "" || caData == "" {
		return nil, fmt.Errorf("%s needs %s and %s", envEKSCluster, envEKSEndpoint, envEKSCAData)
	}
	awsCfg, err := awsconfig.LoadDefaultConfig(ctx)
	if err != nil {
		return nil, err
	}
	transport, err := caTransport(caData, "")
	if err != nil {
		return nil, err
	}
	tokens := &eksTokens{
		cluster: cluster,
		presign: sts.NewPresignClient(sts.NewFromConfig(awsCfg, func(o *sts.Options) {
			o.EndpointOptions.UseFIPSEndpoint = aws.FIPSEndpointStateDisabled
		})),
	}
	return &HTTPTokenReviewer{
		Client: &http.Client{Timeout: tokenReviewTimeout, Transport: &bearerTransport{base: transport, token: tokens.token}},
		Host:   endpoint,
	}, nil
}

func caTransport(caData, serverName string) (*http.Transport, error) {
	pem, err := base64.StdEncoding.DecodeString(caData)
	if err != nil {
		return nil, errors.New("the cluster CA is not base64")
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(pem) {
		return nil, errors.New("the cluster CA holds no certificate")
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	transport.TLSClientConfig = &tls.Config{RootCAs: roots, ServerName: serverName, MinVersion: tls.VersionTLS12}
	return transport, nil
}

type bearerTransport struct {
	base  http.RoundTripper
	token func(context.Context) (string, error)
}

func (t *bearerTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	token, err := t.token(request.Context())
	if err != nil {
		return nil, err
	}
	request = request.Clone(request.Context())
	request.Header.Set("Authorization", "Bearer "+token)
	return t.base.RoundTrip(request)
}

// eksTokens mints an EKS bearer token, a presigned STS GetCallerIdentity URL that names the
// cluster in a signed header, and reuses it until it nears the end of its lifetime.
type eksTokens struct {
	cluster string
	presign *sts.PresignClient

	mu       sync.Mutex
	current  string
	mintedAt time.Time
}

func (e *eksTokens) token(ctx context.Context) (string, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.current != "" && time.Since(e.mintedAt) < eksTokenLifetime {
		return e.current, nil
	}
	presigned, err := e.presign.PresignGetCallerIdentity(ctx, &sts.GetCallerIdentityInput{}, func(o *sts.PresignOptions) {
		o.ClientOptions = append(o.ClientOptions, func(options *sts.Options) {
			options.APIOptions = append(options.APIOptions,
				smithyhttp.SetHeaderValue(eksClusterHeader, e.cluster),
				smithyhttp.SetHeaderValue(eksPresignExpiresHeader, eksPresignExpiresSeconds),
			)
		})
	})
	if err != nil {
		return "", fmt.Errorf("the EKS token could not be signed: %w", err)
	}
	e.current = eksTokenPrefix + base64.RawURLEncoding.EncodeToString([]byte(presigned.URL))
	e.mintedAt = time.Now()
	return e.current, nil
}

type namespaceEntry struct {
	data   map[string]string
	readAt time.Time
}

// metadataNamespaces reads a namespace's data through the metadata manager the server's own
// persistence factory creates, and keeps each read for ttl.
type metadataNamespaces struct {
	ttl time.Duration

	mu      sync.Mutex
	manager persistence.MetadataManager
	entries map[string]namespaceEntry
}

func (n *metadataNamespaces) factoryProvider(params persistenceClient.NewFactoryParams) persistenceClient.Factory {
	return &metadataCapture{Factory: persistenceClient.FactoryProvider(params), namespaces: n}
}

type metadataCapture struct {
	persistenceClient.Factory
	namespaces *metadataNamespaces
}

func (f *metadataCapture) NewMetadataManager() (persistence.MetadataManager, error) {
	manager, err := f.Factory.NewMetadataManager()
	if err == nil {
		f.namespaces.mu.Lock()
		if f.namespaces.manager == nil {
			f.namespaces.manager = manager
		}
		f.namespaces.mu.Unlock()
	}
	return manager, err
}

func (n *metadataNamespaces) Data(ctx context.Context, name string) (map[string]string, error) {
	n.mu.Lock()
	entry, ok := n.entries[name]
	manager := n.manager
	n.mu.Unlock()
	if ok && time.Since(entry.readAt) < n.ttl {
		return entry.data, nil
	}
	if manager == nil {
		return nil, errors.New("the namespace store is not open yet")
	}
	response, err := manager.GetNamespace(headers.SetCallerInfo(ctx, headers.SystemBackgroundHighCallerInfo), &persistence.GetNamespaceRequest{Name: name})
	if err != nil {
		return nil, err
	}
	data := response.Namespace.GetInfo().GetData()
	n.mu.Lock()
	n.entries[name] = namespaceEntry{data: data, readAt: time.Now()}
	n.mu.Unlock()
	return data, nil
}
