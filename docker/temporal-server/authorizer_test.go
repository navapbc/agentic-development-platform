package main

import (
	"context"
	"errors"
	"testing"

	commonpb "go.temporal.io/api/common/v1"
	taskqueuepb "go.temporal.io/api/taskqueue/v1"
	updatepb "go.temporal.io/api/update/v1"
	"go.temporal.io/api/workflowservice/v1"
	tokenspb "go.temporal.io/server/api/token/v1"
	"go.temporal.io/server/common/authorization"
	"go.temporal.io/server/common/tasktoken"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
)

const (
	workflowAPI = "/temporal.api.workflowservice.v1.WorkflowService/"
	operatorAPI = "/temporal.api.operatorservice.v1.OperatorService/"
)

type fakeNamespaces map[string]map[string]string

func (f fakeNamespaces) Data(_ context.Context, name string) (map[string]string, error) {
	data, ok := f[name]
	if !ok {
		return nil, errors.New("namespace not found")
	}
	return data, nil
}

func testAuthorizer() *Authorizer {
	return NewAuthorizer(
		TaskQueues{Run: "agent-platform", Review: "agent-platform-review"},
		fakeNamespaces{
			"tenant-adp":  {},
			"tenant-beta": {},
			"tenant-gone": {disabledNamespaceKey: "true"},
			"platform":    {},
		},
	)
}

func activityToken(t *testing.T, scheduledEventID int64) []byte {
	t.Helper()
	token, err := tasktoken.NewSerializer().Serialize(&tokenspb.Task{
		NamespaceId:      "namespace-id",
		WorkflowId:       "run-1",
		RunId:            "run-id",
		ScheduledEventId: scheduledEventID,
		Attempt:          1,
		ActivityId:       "1",
		ActivityType:     "invoke_model",
	})
	if err != nil {
		t.Fatal(err)
	}
	return token
}

func signal(namespace, name string) *workflowservice.SignalWorkflowExecutionRequest {
	return &workflowservice.SignalWorkflowExecutionRequest{
		Namespace:         namespace,
		WorkflowExecution: &commonpb.WorkflowExecution{WorkflowId: "run-1"},
		SignalName:        name,
	}
}

func update(namespace, name string) *workflowservice.UpdateWorkflowExecutionRequest {
	return &workflowservice.UpdateWorkflowExecutionRequest{
		Namespace: namespace,
		Request:   &updatepb.Request{Input: &updatepb.Input{Name: name}},
	}
}

func multiOperation(namespace, updateName string) *workflowservice.ExecuteMultiOperationRequest {
	return &workflowservice.ExecuteMultiOperationRequest{
		Namespace: namespace,
		Operations: []*workflowservice.ExecuteMultiOperationRequest_Operation{
			{Operation: &workflowservice.ExecuteMultiOperationRequest_Operation_StartWorkflow{
				StartWorkflow: &workflowservice.StartWorkflowExecutionRequest{Namespace: namespace, WorkflowId: "run-1"},
			}},
			{Operation: &workflowservice.ExecuteMultiOperationRequest_Operation_UpdateWorkflow{
				UpdateWorkflow: update(namespace, updateName),
			}},
		},
	}
}

func poll(api, namespace, queue string) authorization.CallTarget {
	return authorization.CallTarget{
		APIName:   workflowAPI + api,
		Namespace: namespace,
		Request:   &workflowservice.PollActivityTaskQueueRequest{Namespace: namespace, TaskQueue: &taskqueuepb.TaskQueue{Name: queue}},
	}
}

func call(api, namespace string, request any) authorization.CallTarget {
	return authorization.CallTarget{APIName: api, Namespace: namespace, Request: request}
}

type authorizationCase struct {
	name   string
	claims *authorization.Claims
	target authorization.CallTarget
}

func decide(t *testing.T, c authorizationCase) authorization.Decision {
	t.Helper()
	target := c.target
	result, err := testAuthorizer().Authorize(context.Background(), c.claims, &target)
	if err != nil {
		t.Fatalf("%s: %v", c.name, err)
	}
	return result.Decision
}

func TestATenantReachesTheAPIsItsWorkersAndRunsUseInItsOwnNamespace(t *testing.T) {
	adp := TenantClaims("adp", "activity-worker")
	ns := "tenant-adp"
	completed := &workflowservice.RespondActivityTaskCompletedRequest{Namespace: ns, TaskToken: activityToken(t, 5)}
	failed := &workflowservice.RespondActivityTaskFailedRequest{Namespace: ns, TaskToken: activityToken(t, 5)}
	canceled := &workflowservice.RespondActivityTaskCanceledRequest{Namespace: ns, TaskToken: activityToken(t, 5)}
	heartbeat := &workflowservice.RecordActivityTaskHeartbeatRequest{Namespace: ns, TaskToken: activityToken(t, 5)}
	cases := []authorizationCase{
		{"poll the run queue", adp, poll("PollActivityTaskQueue", ns, "agent-platform-adp")},
		{"poll the review queue", adp, poll("PollActivityTaskQueue", ns, "agent-platform-review-adp")},
		{"complete an activity", adp, call(workflowAPI+"RespondActivityTaskCompleted", ns, completed)},
		{"fail an activity", adp, call(workflowAPI+"RespondActivityTaskFailed", ns, failed)},
		{"cancel an activity", adp, call(workflowAPI+"RespondActivityTaskCanceled", ns, canceled)},
		{"heartbeat an activity", adp, call(workflowAPI+"RecordActivityTaskHeartbeat", ns, heartbeat)},
		{"start a run", adp, call(workflowAPI+"StartWorkflowExecution", ns, &workflowservice.StartWorkflowExecutionRequest{Namespace: ns})},
		{"signal a run", adp, call(workflowAPI+"SignalWorkflowExecution", ns, signal(ns, "resume"))},
		{"signal with start", adp, call(workflowAPI+"SignalWithStartWorkflowExecution", ns, &workflowservice.SignalWithStartWorkflowExecutionRequest{Namespace: ns, SignalName: "resume"})},
		{"update a run", adp, call(workflowAPI+"UpdateWorkflowExecution", ns, update(ns, "apply_gate_decision"))},
		{"update with start", adp, call(workflowAPI+"ExecuteMultiOperation", ns, multiOperation(ns, "apply_gate_decision"))},
		{"await an update", adp, call(workflowAPI+"PollWorkflowExecutionUpdate", ns, &workflowservice.PollWorkflowExecutionUpdateRequest{Namespace: ns})},
		{"query a run", adp, call(workflowAPI+"QueryWorkflow", ns, &workflowservice.QueryWorkflowRequest{Namespace: ns})},
		{"describe a run", adp, call(workflowAPI+"DescribeWorkflowExecution", ns, &workflowservice.DescribeWorkflowExecutionRequest{Namespace: ns})},
		{"read a run's history", adp, call(workflowAPI+"GetWorkflowExecutionHistory", ns, &workflowservice.GetWorkflowExecutionHistoryRequest{Namespace: ns})},
		{"list runs", adp, call(workflowAPI+"ListWorkflowExecutions", ns, &workflowservice.ListWorkflowExecutionsRequest{Namespace: ns})},
		{"terminate a run", adp, call(workflowAPI+"TerminateWorkflowExecution", ns, &workflowservice.TerminateWorkflowExecutionRequest{Namespace: ns})},
		{"repin a run", adp, call(workflowAPI+"UpdateWorkflowExecutionOptions", ns, &workflowservice.UpdateWorkflowExecutionOptionsRequest{Namespace: ns})},
		{"create a schedule", adp, call(workflowAPI+"CreateSchedule", ns, &workflowservice.CreateScheduleRequest{Namespace: ns})},
		{"trigger a schedule", adp, call(workflowAPI+"PatchSchedule", ns, &workflowservice.PatchScheduleRequest{Namespace: ns})},
		{"delete a schedule", adp, call(workflowAPI+"DeleteSchedule", ns, &workflowservice.DeleteScheduleRequest{Namespace: ns})},
		{"read the current build", adp, call(workflowAPI+"DescribeWorkerDeployment", ns, &workflowservice.DescribeWorkerDeploymentRequest{Namespace: ns})},
		{"describe its namespace", adp, call(workflowAPI+"DescribeNamespace", ns, &workflowservice.DescribeNamespaceRequest{Namespace: ns})},
		{"read the server's capabilities", adp, call(workflowAPI+"GetSystemInfo", "", &workflowservice.GetSystemInfoRequest{})},
	}
	for _, c := range cases {
		if got := decide(t, c); got != authorization.DecisionAllow {
			t.Errorf("%s: tenant adp was refused", c.name)
		}
	}
}

func TestATenantIsRefusedEveryAPIOutsideItsAllowlist(t *testing.T) {
	adp := TenantClaims("adp", "activity-worker")
	ns := "tenant-adp"
	cases := []authorizationCase{
		{"poll workflow tasks on its own queue", adp, call(workflowAPI+"PollWorkflowTaskQueue", ns, &workflowservice.PollWorkflowTaskQueueRequest{Namespace: ns, TaskQueue: &taskqueuepb.TaskQueue{Name: "agent-platform-adp"}})},
		{"complete a workflow task", adp, call(workflowAPI+"RespondWorkflowTaskCompleted", ns, &workflowservice.RespondWorkflowTaskCompletedRequest{Namespace: ns})},
		{"fail a workflow task", adp, call(workflowAPI+"RespondWorkflowTaskFailed", ns, &workflowservice.RespondWorkflowTaskFailedRequest{Namespace: ns})},
		{"complete an activity by id", adp, call(workflowAPI+"RespondActivityTaskCompletedById", ns, &workflowservice.RespondActivityTaskCompletedByIdRequest{Namespace: ns})},
		{"fail an activity by id", adp, call(workflowAPI+"RespondActivityTaskFailedById", ns, &workflowservice.RespondActivityTaskFailedByIdRequest{Namespace: ns})},
		{"cancel an activity by id", adp, call(workflowAPI+"RespondActivityTaskCanceledById", ns, &workflowservice.RespondActivityTaskCanceledByIdRequest{Namespace: ns})},
		{"heartbeat an activity by id", adp, call(workflowAPI+"RecordActivityTaskHeartbeatById", ns, &workflowservice.RecordActivityTaskHeartbeatByIdRequest{Namespace: ns})},
		{"complete an activity through a token naming no scheduled event", adp, call(workflowAPI+"RespondActivityTaskCompleted", ns, &workflowservice.RespondActivityTaskCompletedRequest{Namespace: ns, TaskToken: activityToken(t, 0)})},
		{"complete an activity through a token that does not decode", adp, call(workflowAPI+"RespondActivityTaskCompleted", ns, &workflowservice.RespondActivityTaskCompletedRequest{Namespace: ns, TaskToken: []byte("forged")})},
		{"reset a run", adp, call(workflowAPI+"ResetWorkflowExecution", ns, &workflowservice.ResetWorkflowExecutionRequest{Namespace: ns})},
		{"start a batch operation", adp, call(workflowAPI+"StartBatchOperation", ns, &workflowservice.StartBatchOperationRequest{Namespace: ns})},
		{"pause an activity", adp, call(workflowAPI+"PauseActivity", ns, &workflowservice.PauseActivityRequest{Namespace: ns})},
		{"reset an activity", adp, call(workflowAPI+"ResetActivity", ns, &workflowservice.ResetActivityRequest{Namespace: ns})},
		{"change an activity's options", adp, call(workflowAPI+"UpdateActivityOptions", ns, &workflowservice.UpdateActivityOptionsRequest{Namespace: ns})},
		{"register a namespace", adp, call(workflowAPI+"RegisterNamespace", "tenant-adp2", &workflowservice.RegisterNamespaceRequest{Namespace: "tenant-adp2"})},
		{"update its namespace", adp, call(workflowAPI+"UpdateNamespace", ns, &workflowservice.UpdateNamespaceRequest{Namespace: ns})},
		{"list namespaces", adp, call(workflowAPI+"ListNamespaces", "", &workflowservice.ListNamespacesRequest{})},
		{"add a search attribute", adp, call(operatorAPI+"AddSearchAttributes", ns, nil)},
		{"move the current build", adp, call(workflowAPI+"SetWorkerDeploymentCurrentVersion", ns, &workflowservice.SetWorkerDeploymentCurrentVersionRequest{Namespace: ns})},
		{"poll an unnamed queue", adp, poll("PollActivityTaskQueue", ns, "agent-platform")},
	}
	for _, c := range cases {
		if got := decide(t, c); got == authorization.DecisionAllow {
			t.Errorf("%s: tenant adp was admitted", c.name)
		}
	}
}

func TestATenantReachesNoOtherNamespace(t *testing.T) {
	beta := TenantClaims("beta", "activity-worker")
	cases := []authorizationCase{
		{"signal a run of another tenant", beta, call(workflowAPI+"SignalWorkflowExecution", "tenant-adp", signal("tenant-adp", "resume"))},
		{"poll another tenant's queue in its namespace", beta, poll("PollActivityTaskQueue", "tenant-adp", "agent-platform-adp")},
		{"poll another tenant's queue from its own namespace", beta, poll("PollActivityTaskQueue", "tenant-beta", "agent-platform-adp")},
		{"start a run in the platform namespace", beta, call(workflowAPI+"StartWorkflowExecution", "platform", &workflowservice.StartWorkflowExecutionRequest{Namespace: "platform"})},
		{"describe another tenant's namespace", beta, call(workflowAPI+"DescribeNamespace", "tenant-adp", &workflowservice.DescribeNamespaceRequest{Namespace: "tenant-adp"})},
		{"describe a namespace by id", beta, call(workflowAPI+"DescribeNamespace", "", &workflowservice.DescribeNamespaceRequest{Id: "namespace-id"})},
	}
	for _, c := range cases {
		if got := decide(t, c); got == authorization.DecisionAllow {
			t.Errorf("%s: tenant beta was admitted", c.name)
		}
	}
}

func TestATenantCannotSendAPlatformOnlySignalOrUpdate(t *testing.T) {
	beta := TenantClaims("beta", "activity-worker")
	ns := "tenant-beta"
	for _, name := range PlatformOnlyMessageNames() {
		cases := []authorizationCase{
			{"signal " + name, beta, call(workflowAPI+"SignalWorkflowExecution", ns, signal(ns, name))},
			{"signal with start " + name, beta, call(workflowAPI+"SignalWithStartWorkflowExecution", ns, &workflowservice.SignalWithStartWorkflowExecutionRequest{Namespace: ns, SignalName: name})},
			{"update " + name, beta, call(workflowAPI+"UpdateWorkflowExecution", ns, update(ns, name))},
			{"update with start " + name, beta, call(workflowAPI+"ExecuteMultiOperation", ns, multiOperation(ns, name))},
		}
		for _, c := range cases {
			if got := decide(t, c); got == authorization.DecisionAllow {
				t.Errorf("%s: tenant beta was admitted", c.name)
			}
		}
	}
}

func TestThePlatformOnlyNamesCoverTheGovernanceMessages(t *testing.T) {
	names := map[string]bool{}
	for _, name := range PlatformOnlyMessageNames() {
		names[name] = true
	}
	for _, name := range []string{"tenant_lifecycle", "resume_limit_park", "apply_review_verification"} {
		if !names[name] {
			t.Errorf("%s is not platform-only", name)
		}
	}
}

func TestATenantIsRefusedEveryCallIntoItsDisabledNamespace(t *testing.T) {
	gone := TenantClaims("gone", "activity-worker")
	ns := "tenant-gone"
	cases := []authorizationCase{
		{"poll its queue", gone, poll("PollActivityTaskQueue", ns, "agent-platform-gone")},
		{"describe its namespace", gone, call(workflowAPI+"DescribeNamespace", ns, &workflowservice.DescribeNamespaceRequest{Namespace: ns})},
		{"signal a run", gone, call(workflowAPI+"SignalWorkflowExecution", ns, signal(ns, "resume"))},
		{"list runs", gone, call(workflowAPI+"ListWorkflowExecutions", ns, &workflowservice.ListWorkflowExecutionsRequest{Namespace: ns})},
	}
	for _, c := range cases {
		if got := decide(t, c); got == authorization.DecisionAllow {
			t.Errorf("%s: tenant gone was admitted while disabled", c.name)
		}
	}
}

func TestATenantIsRefusedWhenItsNamespaceDataCannotBeRead(t *testing.T) {
	unknown := TenantClaims("newcomer", "activity-worker")
	ns := "tenant-newcomer"
	c := authorizationCase{"list runs", unknown, call(workflowAPI+"ListWorkflowExecutions", ns, &workflowservice.ListWorkflowExecutionsRequest{Namespace: ns})}
	if got := decide(t, c); got == authorization.DecisionAllow {
		t.Error("a tenant was admitted to a namespace whose data could not be read")
	}
}

func TestThePlatformReachesEveryNamespaceAndEveryAPI(t *testing.T) {
	platform := PlatformClaims("workflow-worker")
	cases := []authorizationCase{
		{"signal tenant_lifecycle to a tenant run", platform, call(workflowAPI+"SignalWorkflowExecution", "tenant-adp", signal("tenant-adp", "tenant_lifecycle"))},
		{"signal tenant_lifecycle in a disabled namespace", platform, call(workflowAPI+"SignalWorkflowExecution", "tenant-gone", signal("tenant-gone", "tenant_lifecycle"))},
		{"update a run in the platform namespace", platform, call(workflowAPI+"UpdateWorkflowExecution", "platform", update("platform", "resume_limit_park"))},
		{"poll workflow tasks on a tenant queue", platform, call(workflowAPI+"PollWorkflowTaskQueue", "tenant-adp", &workflowservice.PollWorkflowTaskQueueRequest{Namespace: "tenant-adp"})},
		{"register a tenant namespace", platform, call(workflowAPI+"RegisterNamespace", "tenant-gamma", &workflowservice.RegisterNamespaceRequest{Namespace: "tenant-gamma"})},
		{"list namespaces", platform, call(workflowAPI+"ListNamespaces", "", &workflowservice.ListNamespacesRequest{})},
	}
	for _, c := range cases {
		if got := decide(t, c); got != authorization.DecisionAllow {
			t.Errorf("%s: the platform was refused", c.name)
		}
	}
}

func TestTheServerSystemWorkerReachesEveryNamespaceThroughTheInternalFrontend(t *testing.T) {
	internal, err := authorization.NewInternalClaimMapper().GetClaims(&authorization.AuthInfo{})
	if err != nil {
		t.Fatal(err)
	}
	cases := []authorizationCase{
		{"start a scheduled run", internal, call(workflowAPI+"StartWorkflowExecution", "tenant-adp", &workflowservice.StartWorkflowExecutionRequest{Namespace: "tenant-adp"})},
		{"delete a namespace", internal, call(operatorAPI+"DeleteNamespace", "tenant-gone", nil)},
	}
	for _, c := range cases {
		if got := decide(t, c); got != authorization.DecisionAllow {
			t.Errorf("%s: the system worker was refused", c.name)
		}
	}
}

func TestACallerWithoutATokenReachesOnlyTheHealthChecks(t *testing.T) {
	cases := []authorizationCase{
		{"gRPC health", nil, call(healthpb.Health_Check_FullMethodName, "", nil)},
		{"system info", nil, call(workflowAPI+"GetSystemInfo", "", &workflowservice.GetSystemInfoRequest{})},
	}
	for _, c := range cases {
		if got := decide(t, c); got != authorization.DecisionAllow {
			t.Errorf("%s: a caller without a token was refused", c.name)
		}
	}
	refused := authorizationCase{"describe a namespace", nil, call(workflowAPI+"DescribeNamespace", "tenant-adp", &workflowservice.DescribeNamespaceRequest{Namespace: "tenant-adp"})}
	if got := decide(t, refused); got == authorization.DecisionAllow {
		t.Error("a caller without a token was admitted")
	}
}
