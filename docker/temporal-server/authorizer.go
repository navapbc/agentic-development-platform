package main

import (
	"context"
	"fmt"
	"strings"

	"go.temporal.io/api/workflowservice/v1"
	"go.temporal.io/server/common/api"
	"go.temporal.io/server/common/authorization"
	"go.temporal.io/server/common/tasktoken"
)

const (
	PlatformNamespace     = "platform"
	TenantNamespacePrefix = "tenant-"
	disabledNamespaceKey  = "agentic.disabled"

	tenantAuthType   = "tenant"
	platformAuthType = "platform"
)

// platformOnlyMessageNames are the signal and update names only a platform identity sends: the
// tenant lifecycle signal, the limit park resume, the review verification result, and an
// administrator's approval of a tenant removal or purge.
// services/orchestration/task_queues.py holds the same names, and a unit test keeps them equal.
var platformOnlyMessageNames = []string{
	"tenant_lifecycle",
	"resume_limit_park",
	"apply_review_verification",
	"approve_tenant_destruction",
}

func PlatformOnlyMessageNames() []string {
	return append([]string(nil), platformOnlyMessageNames...)
}

// TaskQueues are the base names of a tenant's queues, which carry the tenant as a suffix.
type TaskQueues struct {
	Run    string
	Review string
}

// NamespaceData reads the data map of a registered namespace.
type NamespaceData interface {
	Data(ctx context.Context, name string) (map[string]string, error)
}

// Identity is the verified workload behind a call. Tenant is empty for a platform workload.
type Identity struct {
	Workload string
	Tenant   string
}

func TenantNamespace(tenant string) string {
	return TenantNamespacePrefix + tenant
}

func TenantClaims(tenant, workload string) *authorization.Claims {
	return &authorization.Claims{
		Subject:    fmt.Sprintf("%s%s/%s", TenantNamespacePrefix, tenant, workload),
		Namespaces: map[string]authorization.Role{TenantNamespace(tenant): authorization.RoleWriter},
		AuthType:   tenantAuthType,
		Extensions: Identity{Workload: workload, Tenant: tenant},
	}
}

func PlatformClaims(workload string) *authorization.Claims {
	return &authorization.Claims{
		Subject:    workload,
		System:     authorization.RoleAdmin,
		AuthType:   platformAuthType,
		Extensions: Identity{Workload: workload},
	}
}

type tenantRule func(a *Authorizer, tenant string, request any) string

// tenantAPIs is the allowlist of the APIs a tenant identity reaches in its own namespace. Every
// API it does not name is refused. A rule returns the reason it refuses the request, or "".
var tenantAPIs = map[string]tenantRule{
	"DescribeNamespace":                checkNothing,
	"PollActivityTaskQueue":            (*Authorizer).checkActivityQueue,
	"RespondActivityTaskCompleted":     checkActivityToken,
	"RespondActivityTaskFailed":        checkActivityToken,
	"RespondActivityTaskCanceled":      checkActivityToken,
	"RecordActivityTaskHeartbeat":      checkActivityToken,
	"StartWorkflowExecution":           checkNothing,
	"SignalWorkflowExecution":          checkMessageName,
	"SignalWithStartWorkflowExecution": checkMessageName,
	"UpdateWorkflowExecution":          checkMessageName,
	"ExecuteMultiOperation":            checkMessageName,
	"PollWorkflowExecutionUpdate":      checkNothing,
	"QueryWorkflow":                    checkNothing,
	"DescribeWorkflowExecution":        checkNothing,
	"GetWorkflowExecutionHistory":      checkNothing,
	"ListWorkflowExecutions":           checkNothing,
	"TerminateWorkflowExecution":       checkNothing,
	"UpdateWorkflowExecutionOptions":   checkNothing,
	"CreateSchedule":                   checkNothing,
	"DescribeSchedule":                 checkNothing,
	"UpdateSchedule":                   checkNothing,
	"PatchSchedule":                    checkNothing,
	"DeleteSchedule":                   checkNothing,
	"ListSchedules":                    checkNothing,
	"ListScheduleMatchingTimes":        checkNothing,
	"DescribeWorkerDeployment":         checkNothing,
	"DescribeWorkerDeploymentVersion":  checkNothing,
	"RecordWorkerHeartbeat":            checkNothing,
	"ShutdownWorker":                   checkNothing,
}

// Authorizer admits a platform identity, and the server's own system worker, to every API in
// every namespace. It admits a tenant identity only to the APIs tenantAPIs names, only in the
// tenant's own namespace, and only while that namespace's data does not mark it disabled.
type Authorizer struct {
	queues     TaskQueues
	namespaces NamespaceData
	tokens     *tasktoken.Serializer
	platform   map[string]bool
}

func NewAuthorizer(queues TaskQueues, namespaces NamespaceData) *Authorizer {
	platform := map[string]bool{}
	for _, name := range platformOnlyMessageNames {
		platform[name] = true
	}
	return &Authorizer{queues: queues, namespaces: namespaces, tokens: tasktoken.NewSerializer(), platform: platform}
}

var allow = authorization.Result{Decision: authorization.DecisionAllow}

func deny(reason string) authorization.Result {
	return authorization.Result{Decision: authorization.DecisionDeny, Reason: reason}
}

func (a *Authorizer) Authorize(ctx context.Context, claims *authorization.Claims, target *authorization.CallTarget) (authorization.Result, error) {
	if authorization.IsHealthCheckAPI(target.APIName) {
		return allow, nil
	}
	if claims == nil {
		return deny("the call carries no verified identity"), nil
	}
	if claims.System&authorization.RoleAdmin != 0 {
		return allow, nil
	}
	identity, ok := claims.Extensions.(Identity)
	if !ok || identity.Tenant == "" {
		return deny("the caller is neither a platform nor a tenant identity"), nil
	}
	if reason := a.tenantRefusal(ctx, identity.Tenant, target); reason != "" {
		return deny(reason), nil
	}
	return allow, nil
}

func (a *Authorizer) tenantRefusal(ctx context.Context, tenant string, target *authorization.CallTarget) string {
	method, ok := strings.CutPrefix(target.APIName, api.WorkflowServicePrefix)
	if !ok {
		return "a tenant reaches only workflow service APIs"
	}
	rule, ok := tenantAPIs[method]
	if !ok {
		return method + " is not an API a tenant may call"
	}
	namespace := TenantNamespace(tenant)
	if target.Namespace != namespace {
		return "a tenant reaches only its own namespace"
	}
	data, err := a.namespaces.Data(ctx, namespace)
	if err != nil {
		return "the namespace's state could not be read"
	}
	if data[disabledNamespaceKey] == "true" {
		return "the tenant is disabled"
	}
	return rule(a, tenant, target.Request)
}

func checkNothing(*Authorizer, string, any) string {
	return ""
}

func (a *Authorizer) checkActivityQueue(tenant string, request any) string {
	poll, ok := request.(*workflowservice.PollActivityTaskQueueRequest)
	if !ok {
		return "the request is not an activity poll"
	}
	switch poll.GetTaskQueue().GetName() {
	case a.queues.Run + "-" + tenant, a.queues.Review + "-" + tenant:
		return ""
	}
	return "a tenant polls only its own activity queues"
}

type taskTokenRequest interface {
	GetTaskToken() []byte
}

// checkActivityToken refuses a task token that names no scheduled event, which the server
// resolves by activity ID the way the refused *ById APIs do.
func checkActivityToken(a *Authorizer, _ string, request any) string {
	withToken, ok := request.(taskTokenRequest)
	if !ok {
		return "the request carries no task token"
	}
	token, err := a.tokens.Deserialize(withToken.GetTaskToken())
	if err != nil {
		return "the task token does not decode"
	}
	if token.GetScheduledEventId() <= 0 {
		return "the task token names no scheduled activity"
	}
	return ""
}

func checkMessageName(a *Authorizer, _ string, request any) string {
	for _, name := range messageNames(request) {
		if a.platform[name] {
			return name + " is sent only by the platform"
		}
	}
	return ""
}

func messageNames(request any) []string {
	switch r := request.(type) {
	case *workflowservice.SignalWorkflowExecutionRequest:
		return []string{r.GetSignalName()}
	case *workflowservice.SignalWithStartWorkflowExecutionRequest:
		return []string{r.GetSignalName()}
	case *workflowservice.UpdateWorkflowExecutionRequest:
		return []string{r.GetRequest().GetInput().GetName()}
	case *workflowservice.ExecuteMultiOperationRequest:
		var names []string
		for _, operation := range r.GetOperations() {
			if update := operation.GetUpdateWorkflow(); update != nil {
				names = append(names, update.GetRequest().GetInput().GetName())
			}
		}
		return names
	}
	return nil
}
