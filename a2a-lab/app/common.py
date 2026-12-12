"""What both agents share: their Entra agent identities, a keyless connection to AI Gateway, and telemetry."""

import asyncio
import base64
import json
import os
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

import httpx2
from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential, get_bearer_token_provider
from openai import AsyncOpenAI
from pydantic_ai import Agent
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

GATEWAY_URL = os.environ["AI_GATEWAY_URL"].rstrip("/")
GATEWAY_SCOPE = "https://ai.gateway.azure.com/.default"
MODEL_ALIAS = os.getenv("MODEL_ALIAS", "gpt-5-mini")
TENANT_ID = os.getenv("AZURE_TENANT_ID", "")

TokenProvider = Callable[[], Awaitable[str]]

# In Azure this is the container app's managed identity (AZURE_CLIENT_ID picks which one).
# On a laptop it is your Azure CLI sign-in. The test console calls the gateway with it; the agents use it only
# as the credential of their blueprint, and act as their agent identities.
credential = DefaultAzureCredential()
gateway_token = get_bearer_token_provider(credential, GATEWAY_SCOPE)

# Claims worth showing when explaining a token. Signatures, nonces and session data are left out.
SHOWN_CLAIMS = ["aud", "iss", "sub", "oid", "azp", "appid", "idtyp", "roles", "xms_par_app_azp", "xms_act_fct", "xms_sub_fct", "exp"]


def claims_of(token: str) -> dict:
    """The payload of a JWT, without checking it. For display only: never use this to authorize."""
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def shown_claims(token: str) -> dict:
    claims = claims_of(token)
    return {k: claims[k] for k in SHOWN_CLAIMS if k in claims}


class AgentIdentity:
    """One Microsoft Entra agent identity, and the two-step token exchange that lets a workload act as it.

    The agent identity has no credential of its own. Its blueprint trusts the container app's managed identity
    (a federated identity credential), so:
      0. the managed identity gets a token for api://AzureADTokenExchange,
      1. the blueprint presents it and asks for an exchange token for this agent identity (fmi_path),
      2. the agent identity presents that and gets an access token for the resource.
    The final token's oid is the agent identity, so the gateway's roles, rate limits and logs see the agent.
    """

    def __init__(self, name: str, app_id: str, blueprint_app_id: str):
        self.name, self.app_id, self.blueprint_app_id = name, app_id, blueprint_app_id
        self._managed_identity = ManagedIdentityCredential(client_id=os.getenv("AZURE_CLIENT_ID"))
        self._http = httpx2.AsyncClient(timeout=20)
        self._cache: dict[str, tuple[str, float]] = {}  # scope -> (token, expires at)

    async def _token_request(self, params: dict) -> tuple[str, float]:
        response = await self._http.post(f"https://login.microsoftonline.com/{TENANT_ID}/oauth2/v2.0/token", data=params)
        body = response.json()
        if response.status_code != 200:
            raise PermissionError(f"Entra refused the token request for {self.name}: {body.get('error_description', body)}")
        return body["access_token"], time.time() + int(body.get("expires_in", 3600))

    async def _steps(self, scope: str) -> list[tuple[str, str]]:
        """Run all three steps and return each token with its name. Uncached, so it can be shown."""
        mi_token = (await self._managed_identity.get_token("api://AzureADTokenExchange/.default")).token
        assertion = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        exchange_token, _ = await self._token_request({
            "grant_type": "client_credentials",
            "client_id": self.blueprint_app_id,
            "client_assertion_type": assertion,
            "client_assertion": mi_token,
            "scope": "api://AzureADTokenExchange/.default",
            "fmi_path": self.app_id,  # which agent identity of this blueprint to act as
        })
        access_token, expires = await self._token_request({
            "grant_type": "client_credentials",
            "client_id": self.app_id,
            "client_assertion_type": assertion,
            "client_assertion": exchange_token,
            "scope": scope,
        })
        self._cache[scope] = (access_token, expires)
        return [("managed identity", mi_token), ("blueprint exchange", exchange_token), ("agent identity", access_token)]

    async def token(self, scope: str) -> str:
        cached = self._cache.get(scope)
        if cached and cached[1] - time.time() > 300:
            return cached[0]
        return (await self._steps(scope))[-1][1]

    async def explain(self, scope: str) -> list[dict]:
        """The claims of each step's token, for the console. The tokens themselves never leave the app."""
        return [{"step": name, "claims": shown_claims(token)} for name, token in await self._steps(scope)]

    def provider(self, scope: str) -> TokenProvider:
        return lambda: self.token(scope)


def agent_identities() -> dict[str, AgentIdentity]:
    """The agent identities this app may act as, from AGENT_IDENTITIES ({"name": "app id", ...}).

    Empty on a laptop: the agents then fall back to your Azure CLI sign-in.
    """
    names = json.loads(os.getenv("AGENT_IDENTITIES") or "{}")
    blueprint = os.getenv("AGENT_BLUEPRINT_ID", "")
    return {name: AgentIdentity(name, app_id, blueprint) for name, app_id in names.items()}


def gateway_model(token: TokenProvider = gateway_token) -> OpenAIChatModel:
    """The model alias, called through the gateway with an Entra token."""
    client = AsyncOpenAI(
        base_url=f"{GATEWAY_URL}/default/models/openai/v1",
        api_key=token,  # called before every request, so the token is always fresh
        max_retries=0,  # show a 429 from the gateway instead of hiding it behind retries
    )
    return OpenAIChatModel(MODEL_ALIAS, provider=OpenAIProvider(openai_client=client))


# The MCP client turns a gateway refusal (401, 403, 429) into a generic JSON-RPC error and drops the status.
# A request sets this to a list, and the MCP HTTP client appends every refusal to it, so the request can report it.
gateway_refusals: ContextVar[list | None] = ContextVar("gateway_refusals", default=None)


async def _note_refusal(response) -> None:
    refusals = gateway_refusals.get()
    if refusals is not None and (response.status_code in (401, 403, 429) or response.status_code >= 500):
        refusals.append({"status": response.status_code, "url": str(response.url)})


# The MCP server scales to zero, and waking it takes about 20 seconds: scheduling, image pull, startup. The gateway
# gives up on the backend after about 15 seconds and answers 504, so the first call after an idle period fails.
# These MCP methods change nothing, so they are safe to send again while the backend wakes up. Tool calls are never
# retried: a retried create_order could create two orders.
SAFE_TO_RETRY = {"initialize", "notifications/initialized", "tools/list"}
WAKING = {502, 503, 504}


class RetryWhileBackendWakes(httpx2.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        try:
            method = json.loads(request.content).get("method")
        except (ValueError, AttributeError, httpx2.RequestNotRead):
            method = None
        for attempt in range(4):
            response = await super().handle_async_request(request)
            if method not in SAFE_TO_RETRY or response.status_code not in WAKING or attempt == 3:
                return response
            await response.aclose()
            await asyncio.sleep(5)
        return response


_mcp_http = httpx2.AsyncClient(
    timeout=httpx2.Timeout(60, read=300),
    transport=RetryWhileBackendWakes(),
    event_hooks={"response": [_note_refusal]},
)


def gateway_tools(mcp_server: str, token: TokenProvider = gateway_token) -> MCPToolset:
    """One MCP server published by the gateway. The agent never sees the backend's URL or key."""
    return MCPToolset(
        f"{GATEWAY_URL}/default/toolservers/{mcp_server}/mcp",
        auth=lambda ctx: token(),  # a fresh bearer token for each agent run
        http_client=_mcp_http,
        init_timeout=60,  # the default 5 seconds is shorter than the gateway's wait for a backend that is starting
    )


def http_status(error: BaseException) -> int | None:
    """The HTTP status behind an error, looking through causes and exception groups."""
    seen = set()
    stack = [error]
    while stack:
        e = stack.pop()
        if id(e) in seen:
            continue
        seen.add(id(e))
        for attr in ("status_code", "status"):
            value = getattr(e, attr, None)
            if isinstance(value, int):
                return value
        response = getattr(e, "response", None)
        if isinstance(getattr(response, "status_code", None), int):
            return response.status_code
        stack.extend(getattr(e, "exceptions", []))
        stack.extend(x for x in (e.__cause__, e.__context__) if x is not None)
    return None


def setup_telemetry(service_name: str) -> None:
    """Send traces to Application Insights when it is configured, and trace every agent run."""
    if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
        from azure.monitor.opentelemetry import configure_azure_monitor

        os.environ.setdefault("OTEL_SERVICE_NAME", service_name)
        configure_azure_monitor()
    Agent.instrument_all()


# ---------- A direct call to the database, to show that it fails ----------
# Agents don't need this: they reach orders through the gateway's MCP tools. The lab uses it to show that an agent
# identity can get an Entra token for Cosmos DB, and that Cosmos DB still refuses it, because only the MCP server's
# managed identity holds a data-plane role.

COSMOS_ENDPOINT = os.getenv("COSMOS_ENDPOINT", "")


def cosmos_scope() -> str:
    """The token audience of the Cosmos DB account: https://<account>.documents.azure.com/.default."""
    host = httpx2.URL(COSMOS_ENDPOINT).host
    return f"https://{host}/.default"


async def read_order_directly(token: str, order_id: str = "1001") -> dict:
    """GET one order from the Cosmos DB REST API with an Entra token, skipping the MCP server and the gateway."""
    from email.utils import formatdate
    from urllib.parse import quote

    url = f"{COSMOS_ENDPOINT.rstrip('/')}/dbs/shop/colls/orders/docs/{order_id}"
    headers = {
        "Authorization": quote(f"type=aad&ver=1.0&sig={token}", safe=""),
        "x-ms-date": formatdate(usegmt=True),
        "x-ms-version": "2018-12-31",
        "x-ms-documentdb-partitionkey": f'["{order_id}"]',
    }
    async with httpx2.AsyncClient(timeout=20) as client:
        response = await client.get(url, headers=headers)
    try:
        body = response.json()
    except ValueError:
        body = response.text[:500]
    # Cosmos DB puts the reason in "Errors" (RBAC refusals) or "message" (most other errors).
    if isinstance(body, dict):
        message = " ".join(body.get("Errors", [])) or body.get("message", "")
    else:
        message = str(body)
    return {
        "url": url,
        "status": response.status_code,
        "substatus": response.headers.get("x-ms-substatus"),  # 5302: blocked by data-plane RBAC
        "message": message.split("\r\n")[0][:600],
    }
