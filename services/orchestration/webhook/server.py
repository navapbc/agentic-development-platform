"""HTTP entrypoint for the shared inbound webhook service.

/webhook/pr admits the GitHub repositories of every served tenant and routes each delivery to the
tenant that owns its repository. /webhook/jira/<tenant> admits the Jira projects of one tenant and
hands the issue key to that tenant's task queue. /webhook/jira serves the one tenant of a
single-tenant deployment. /webhook/slack/<tenant> takes the Slack clicks of a tenant whose Slack
transport is webhook and decides them through that tenant's dispatcher, and /webhook/slack serves
the one tenant of a single-tenant deployment. /webhook/slack/_shared takes the clicks of the shared
Slack app, served when the environment defines the shared app and SLACK_SHARED_SIGNING_SECRET is
set, and decides each through the dispatcher of the tenant on the shared app whose escalation.yaml
names the click's channel. A click from the administrator channel of platform-escalation.yaml,
the /adp-tenant command, and its onboarding form are decided under SLACK_PLATFORM_ACTION_KEY and
start the management plane's workflows in the platform namespace. An admitted tenant alert click is
taken on the tenant's worker. With SLACK_SHARED_APP_TOKEN set, the shared app's clicks arrive over a
Socket Mode connection the webhook opens to Slack instead, and are decided the same way. Each
tenant's Slack settings load from the escalation.yaml of its bundle and must pass the Slack policy
of the profile it declares, so a tenant without compliant settings has no Slack settings while
every other tenant is served. A webhook that serves no tenant refuses to start unless it reads the
tenant registry, where it starts with none so the /adp-tenant command can onboard the first.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, BinaryIO, cast

from database.engine import shared_platform_engine
from scripts.config import Settings, configured_log_level, get_settings, to_host_hostport

from services.coordination.idempotency import PostgresSideEffectLedger, SideEffectLedger
from services.http_front_door import (
    REQUEST_TIMEOUT_SECONDS,
    RequestRejected,
    read_bounded_body,
)
from services.integration.integrations import IntegrationsConfig
from services.integration.registry_tenants import LISTED, RegistryTenants, reads_registry
from services.integration.slack.approver_groups import admin_group_refresh, keep_approver_groups
from services.integration.slack.dispatcher import (
    AlertActions,
    DecisionRecords,
    PostgresDecisionRecords,
    SlackDispatcher,
    TemporalWorkflowDecisions,
    WorkflowDecisions,
)
from services.integration.slack.tenant_settings import TenantSlackSettings
from services.integration.tenant_secrets import (
    ESCALATION_ACTION_KEY_ENV_PREFIX,
    SLACK_SIGNING_ENV_PREFIX,
    secret_env_name,
    tenant_secrets,
)
from services.orchestration.alert_actions import ForwardedAlertActions
from services.orchestration.platform_escalation import process_admin_destination
from services.orchestration.webhook.admin_actions import AdminActions, TemporalPlatformOperations
from services.orchestration.webhook.inbound import IntegrationHandler, handle_inbound
from services.orchestration.webhook.jira_events import (
    IssueIntakeStarter,
    TemporalIssueIntake,
    TenantJiraIntakeHandler,
)
from services.orchestration.webhook.pr_events import (
    PostgresWorkflowResolver,
    PrClosedHandler,
    RepositoryTenants,
    TemporalSignaller,
    WorkflowResolver,
    WorkflowSignaller,
)
from services.orchestration.webhook.slack_events import (
    AdminDestinationSource,
    ChannelTenantSource,
    RetainedHolderSource,
    SharedAppSource,
    SharedSlackInteractivity,
    SlackInteractivity,
    SlackRoute,
    SlackSettingsSource,
    shared_app_settings,
)
from services.orchestration.webhook.slack_socket import SharedSlackSocket
from services.orchestration.webhook.tenants import (
    GITHUB_SIGNING_ENV_PREFIX,
    JIRA_SIGNING_ENV_PREFIX,
    RoutedRepositories,
    TenantRouting,
)
from services.orchestration.worker_versioning import repin_if_replayable
from services.repository_intelligence.tenants import served_tenants

logging.basicConfig(level=configured_log_level())
log = logging.getLogger("inbound-webhook")

PORT = 8140
_SERVICE = "inbound-webhook"
JIRA_PATH = "/webhook/jira"
SLACK_PATH = "/webhook/slack"
SHARED_SLACK_PATH = f"{SLACK_PATH}/_shared"


@dataclass(frozen=True)
class Route:
    handler: IntegrationHandler
    allowed: Callable[[], frozenset[str]]
    mode: Callable[[str], str | None]


_INBOUND_SECRETS = {"pr_closed": GITHUB_SIGNING_ENV_PREFIX, "jira_intake": JIRA_SIGNING_ENV_PREFIX}


def webhook_tenants(settings: Settings) -> list[str]:
    """Return the listed tenants and those of the tenant registry that are not removed."""
    tenants = RegistryTenants(settings, served_tenants(settings)).tenants(LISTED)
    if not tenants and not reads_registry(settings):
        raise SystemExit("the webhook serves no tenant. Set TENANTS to the deployment's tenants.")
    return tenants


def integration_secrets(
    tenants: Sequence[str], name: str, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Return the signing secret of each tenant for the named integration."""
    return tenant_secrets(tenants, _INBOUND_SECRETS[name], environ)


def require_webhook_secrets(
    settings: Settings,
    environ: Mapping[str, str] | None = None,
    *,
    modes: Callable[[str], IntegrationsConfig | None],
) -> None:
    """Refuse to serve an integration that a tenant delivers by webhook and no tenant can sign.

    A tenant without its own secret is served for none of its deliveries, and the webhook starts as
    long as one tenant whose mode takes the integration's deliveries has a secret. A tenant whose
    modes are not yet loaded is left out, and its deliveries are answered 503 until they load.
    """
    loaded = {tenant: modes(tenant) for tenant in webhook_tenants(settings)}
    missing: list[str] = []
    for name, prefix in sorted(_INBOUND_SECRETS.items()):
        tenants = [
            tenant
            for tenant, config in loaded.items()
            if config is not None and config.webhook_enabled(name)
        ]
        if not tenants:
            continue
        secrets = integration_secrets(list(loaded), name, environ)
        unsigned = [tenant for tenant in tenants if tenant not in secrets]
        if not secrets:
            missing.append(" or ".join(secret_env_name(prefix, tenant) for tenant in tenants))
        elif unsigned:
            log.warning(
                "%s refuses deliveries for tenants %s, which have no %s<TENANT> secret",
                name,
                ", ".join(unsigned),
                prefix,
            )
    if missing:
        raise SystemExit(f"set {' and '.join(missing)} to accept inbound deliveries")


def pr_repositories(routing: TenantRouting) -> RepositoryTenants:
    return RoutedRepositories(routing, integration_secrets(routing.listed_tenants(), "pr_closed"))


def jira_routes(routing: TenantRouting, starter: IssueIntakeStarter) -> dict[str, Route]:
    """Return the Jira route of each listed tenant, which admits deliveries while it is served."""
    tenants = routing.listed_tenants()
    secrets = integration_secrets(tenants, "jira_intake")
    routes: dict[str, Route] = {}
    for tenant in tenants:
        route = Route(
            handler=TenantJiraIntakeHandler(
                tenant=tenant, secret=secrets.get(tenant, ""), starter=starter
            ),
            allowed=lambda tenant=tenant: routing.jira_projects(tenant),
            mode=lambda tenant: routing.mode(tenant, "jira_intake"),
        )
        routes[f"{JIRA_PATH}/{tenant}"] = route
        if len(tenants) == 1:
            routes[JIRA_PATH] = route
    return routes


@dataclass(frozen=True)
class PerTenant[T]:
    """A value each tenant gets its own of, such as decisions over its namespace's client."""

    make: Callable[[str], T]


def _for_tenant(value: Any, tenant: str) -> Any:
    return value.make(tenant) if isinstance(value, PerTenant) else value


def slack_routes(
    settings: Settings,
    routing: TenantRouting,
    *,
    slack: SlackSettingsSource,
    decisions: WorkflowDecisions | PerTenant[WorkflowDecisions],
    records: DecisionRecords,
    alert_actions: AlertActions | PerTenant[AlertActions] | None = None,
) -> dict[str, SlackInteractivity]:
    """Return the Slack interactivity route of each tenant with a signing secret and action key.

    Each route serves its tenant only while that tenant is admitted and its Slack transport is
    webhook.
    """
    tenants = routing.listed_tenants()
    secrets = tenant_secrets(tenants, SLACK_SIGNING_ENV_PREFIX)
    action_keys = tenant_secrets(tenants, ESCALATION_ACTION_KEY_ENV_PREFIX)
    routes: dict[str, SlackInteractivity] = {}
    for tenant in tenants:
        if tenant not in secrets or tenant not in action_keys:
            log.warning(
                "tenant %s has no Slack interactivity route of its own, because it has no "
                "%s<TENANT> secret or no %s<TENANT> key. A tenant on the shared Slack app "
                "receives its clicks through the shared app's route",
                tenant or "platform",
                SLACK_SIGNING_ENV_PREFIX,
                ESCALATION_ACTION_KEY_ENV_PREFIX,
            )
            continue
        route = SlackInteractivity(
            tenant=tenant,
            secret=secrets[tenant],
            slack=slack,
            dispatcher=SlackDispatcher(
                tenant=tenant,
                action_key=action_keys[tenant].encode(),
                slack_settings=lambda tenant=tenant: slack(tenant),
                decisions=_for_tenant(decisions, tenant),
                records=records,
                alert_actions=_for_tenant(alert_actions, tenant),
            ),
        )
        if tenant:
            routes[f"{SLACK_PATH}/{tenant}"] = route
        if len(tenants) == 1:
            routes[SLACK_PATH] = route
    return routes


def shared_slack_routes(
    settings: Settings,
    routing: TenantRouting,
    *,
    slack: SlackSettingsSource,
    channel_tenant: ChannelTenantSource,
    shared_app: SharedAppSource,
    decisions: WorkflowDecisions,
    records: DecisionRecords,
    retained_holder: RetainedHolderSource,
) -> dict[str, SharedSlackInteractivity]:
    """Return the shared Slack app's route when the shared app's signing secret is set."""
    if not settings.slack_shared_signing_secret:
        return {}
    route = shared_slack_interactivity(
        settings,
        routing,
        slack=slack,
        channel_tenant=channel_tenant,
        shared_app=shared_app,
        decisions=decisions,
        records=records,
        retained_holder=retained_holder,
    )
    return {SHARED_SLACK_PATH: route}


def shared_slack_interactivity(
    settings: Settings,
    routing: TenantRouting,
    *,
    slack: SlackSettingsSource,
    channel_tenant: ChannelTenantSource,
    shared_app: SharedAppSource,
    decisions: WorkflowDecisions | PerTenant[WorkflowDecisions],
    records: DecisionRecords,
    retained_holder: RetainedHolderSource,
    alert_actions: AlertActions | PerTenant[AlertActions] | None = None,
    admin: AdminDestinationSource = lambda: None,
    admin_actions: AdminActions | None = None,
) -> SharedSlackInteractivity:
    """Return the shared Slack app's click handling, with a dispatcher for each listed tenant."""
    action_keys = tenant_secrets(routing.listed_tenants(), ESCALATION_ACTION_KEY_ENV_PREFIX)
    dispatchers = {
        tenant: SlackDispatcher(
            tenant=tenant,
            action_key=key.encode(),
            slack_settings=lambda tenant=tenant: shared_app_settings(slack, tenant),
            decisions=_for_tenant(decisions, tenant),
            records=records,
            alert_actions=_for_tenant(alert_actions, tenant),
        )
        for tenant, key in action_keys.items()
    }
    return SharedSlackInteractivity(
        route=SHARED_SLACK_PATH,
        secret=settings.slack_shared_signing_secret,
        shared_app=shared_app,
        slack=slack,
        channel_tenant=channel_tenant,
        dispatchers=dispatchers,
        records=records,
        retained_holder=retained_holder,
        admin=admin,
        admin_actions=admin_actions,
    )


def admin_actions_for(
    settings: Settings, platform_client: Any, records: DecisionRecords
) -> AdminActions | None:
    """Return the administrator actions, or None without SLACK_PLATFORM_ACTION_KEY."""
    from services.integration.slack.poster_client import PostingFailed, open_view

    if not settings.slack_platform_action_key:
        log.warning(
            "administrator actions are refused, because SLACK_PLATFORM_ACTION_KEY is not set"
        )
        return None

    def open_form(trigger_id: str, view: dict[str, Any]) -> bool:
        try:
            open_view(settings, trigger_id=trigger_id, view=view, timeout=3.0)
        except PostingFailed as exc:
            log.warning("the onboarding form was not opened, because %s", exc)
            return False
        return True

    return AdminActions(
        action_key=settings.slack_platform_action_key.encode(),
        records=records,
        platform=TemporalPlatformOperations(platform_client, open_form),
    )


def shared_slack_delivery(
    settings: Settings,
    route: SharedSlackInteractivity,
    shared_app: SharedAppSource,
    loop: asyncio.AbstractEventLoop,
) -> dict[str, SharedSlackInteractivity]:
    """Start the Socket Mode consumer with SLACK_SHARED_APP_TOKEN, and return the request URL
    route to serve with SLACK_SHARED_SIGNING_SECRET."""
    if settings.slack_shared_app_token:
        SharedSlackSocket(route, settings.slack_shared_app_token, shared_app, loop).start()
    return {SHARED_SLACK_PATH: route} if settings.slack_shared_signing_secret else {}


def build_routes_for(
    settings: Settings,
    *,
    routing: TenantRouting,
    signaller: WorkflowSignaller,
    starter: IssueIntakeStarter,
    resolver: WorkflowResolver | None = None,
) -> dict[str, Route]:
    pr_closed = PrClosedHandler(
        tenants=pr_repositories(routing),
        resolver=resolver or PostgresWorkflowResolver(),
        signaller=signaller,
    )
    return {
        "/webhook/pr": Route(
            handler=pr_closed,
            allowed=routing.github_repositories,
            mode=lambda tenant: routing.mode(tenant, "pr_closed"),
        ),
        **jira_routes(routing, starter),
    }


async def build_routes(settings: Settings, routing: TenantRouting) -> dict[str, Route | SlackRoute]:
    from services import temporal_client
    from services.orchestration.task_queues import PLATFORM_NAMESPACE

    clients = temporal_client.TenantClients(
        await temporal_client.connect(to_host_hostport(settings.temporal_host), settings)
    )
    slack = TenantSlackSettings(settings, routing)
    await slack.refresh_then_start()

    def tenant_decisions(tenant: str) -> WorkflowDecisions:
        client = clients.for_tenant(tenant)
        return TemporalWorkflowDecisions(
            client,
            repin=lambda workflow_id: repin_if_replayable(client, settings, workflow_id),
            settings=settings,
        )

    def tenant_alert_actions(tenant: str) -> AlertActions:
        return ForwardedAlertActions(clients.for_tenant(tenant), settings)

    decisions = PerTenant(tenant_decisions)
    records = PostgresDecisionRecords(shared_platform_engine())
    alert_actions = PerTenant(tenant_alert_actions)
    shared: dict[str, SharedSlackInteractivity] = {}
    if settings.slack_shared_signing_secret or settings.slack_shared_app_token:
        route = shared_slack_interactivity(
            settings,
            routing,
            slack=slack.slack,
            channel_tenant=slack.channel_tenant,
            shared_app=slack.shared_app,
            decisions=decisions,
            records=records,
            retained_holder=slack.retained_holder,
            alert_actions=alert_actions,
            admin=process_admin_destination,
            admin_actions=admin_actions_for(
                settings,
                await temporal_client.connect(
                    to_host_hostport(settings.temporal_host),
                    settings,
                    namespace=PLATFORM_NAMESPACE,
                ),
                records,
            ),
        )
        shared = shared_slack_delivery(
            settings, route, slack.shared_app, asyncio.get_running_loop()
        )
    return {
        **build_routes_for(
            settings,
            routing=routing,
            signaller=TemporalSignaller(clients.for_tenant),
            starter=TemporalIssueIntake(clients.for_tenant, settings),
        ),
        **slack_routes(
            settings,
            routing,
            slack=slack.slack,
            decisions=decisions,
            records=records,
            alert_actions=alert_actions,
        ),
        **shared,
    }


async def route_inbound(
    route: Route,
    body: bytes,
    headers: Mapping[str, str],
    *,
    ledger: SideEffectLedger,
) -> tuple[int, dict[str, Any]]:
    return await handle_inbound(
        body,
        headers,
        handler=route.handler,
        allowed=await asyncio.to_thread(route.allowed),
        ledger=ledger,
        mode=route.mode,
    )


def build_handler(
    routes: Mapping[str, Route | SlackRoute],
    ledger: SideEffectLedger,
    settings: Settings,
    loop: asyncio.AbstractEventLoop,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT_SECONDS

        def do_GET(self) -> None:
            if self.path in ("/health", "/healthz", "/"):
                self._respond(200, {"status": "ok", "service": _SERVICE})
            else:
                self._respond(404, {"error": "not found"})

        def do_POST(self) -> None:
            route = routes.get(self.path)
            if route is None:
                self._respond(404, {"error": "not found"})
                return
            try:
                body = read_bounded_body(
                    cast(BinaryIO, self.rfile), cast(Mapping[str, str], self.headers)
                )
            except RequestRejected as exc:
                self.close_connection = True
                self._respond(exc.status, {"error": exc.message})
                return
            if isinstance(route, SlackRoute):
                self._slack(route, body)
                return
            code, payload = asyncio.run_coroutine_threadsafe(
                route_inbound(
                    route,
                    body,
                    cast("dict[str, str]", self.headers),
                    ledger=ledger,
                ),
                loop,
            ).result()
            self._respond(code, payload)

        def _slack(self, route: SlackRoute, body: bytes) -> None:
            reply = asyncio.run_coroutine_threadsafe(
                route.handle(body, cast("dict[str, str]", self.headers)), loop
            ).result()
            if reply.status != 200:
                self._respond(reply.status, {"error": reply.error})
                return
            if reply.body is not None:
                self._respond(200, reply.body)
                return
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            if reply.follow_up is not None:
                asyncio.run_coroutine_threadsafe(route.send_follow_up(reply.follow_up), loop)

        def _respond(self, code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler


async def keep_admin_groups(settings: Settings) -> None:
    """Refresh the administrator groups on the webhook's event loop.

    The refresh is built here rather than on the main thread, because its database engine is
    bound to the loop that is running when it is created.
    """
    refresh = admin_group_refresh(settings)
    if refresh is not None:
        await keep_approver_groups(refresh)


def _log_admin_group_failure(future: Any) -> None:
    if not future.cancelled() and future.exception() is not None:
        log.error("the administrator group refresh stopped", exc_info=future.exception())


def main() -> None:
    settings = get_settings()
    routing = TenantRouting(settings)
    require_webhook_secrets(settings, modes=routing.integrations)
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, name="inbound-webhook-loop", daemon=True).start()
    routes = asyncio.run_coroutine_threadsafe(build_routes(settings, routing), loop).result()
    asyncio.run_coroutine_threadsafe(keep_admin_groups(settings), loop).add_done_callback(
        _log_admin_group_failure
    )
    ledger = PostgresSideEffectLedger()
    handler = build_handler(routes, ledger, settings, loop)
    log.info(
        "%s listening on %s:%d for %s",
        _SERVICE,
        settings.bind_host,
        PORT,
        ", ".join(sorted(routes)),
    )
    ThreadingHTTPServer((settings.bind_host, PORT), handler).serve_forever()


if __name__ == "__main__":
    main()
