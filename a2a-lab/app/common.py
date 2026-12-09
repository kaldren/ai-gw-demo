"""What both agents share: a keyless connection to AI Gateway for models and MCP tools, and telemetry."""

import os

from azure.identity.aio import DefaultAzureCredential, get_bearer_token_provider
from openai import AsyncOpenAI
from pydantic_ai import Agent
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

GATEWAY_URL = os.environ["AI_GATEWAY_URL"].rstrip("/")
MODEL_ALIAS = os.getenv("MODEL_ALIAS", "gpt-5-mini")

# In Azure this is the container app's managed identity (AZURE_CLIENT_ID picks which one).
# On a laptop it is your Azure CLI sign-in. Either way, no gateway key exists in the app.
credential = DefaultAzureCredential()
gateway_token = get_bearer_token_provider(credential, "https://ai.gateway.azure.com/.default")


def gateway_model() -> OpenAIChatModel:
    """The model alias, called through the gateway with an Entra token."""
    client = AsyncOpenAI(
        base_url=f"{GATEWAY_URL}/default/models/openai/v1",
        api_key=gateway_token,  # called before every request, so the token is always fresh
        max_retries=0,  # show a 429 from the gateway instead of hiding it behind retries
    )
    return OpenAIChatModel(MODEL_ALIAS, provider=OpenAIProvider(openai_client=client))


def gateway_tools(mcp_server: str) -> MCPToolset:
    """One MCP server published by the gateway. The agent never sees the backend's URL or key."""
    return MCPToolset(
        f"{GATEWAY_URL}/default/toolservers/{mcp_server}/mcp",
        auth=lambda ctx: gateway_token(),  # a fresh bearer token for each agent run
    )


def setup_telemetry(service_name: str) -> None:
    """Send traces to Application Insights when it is configured, and trace every agent run."""
    if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
        from azure.monitor.opentelemetry import configure_azure_monitor

        os.environ.setdefault("OTEL_SERVICE_NAME", service_name)
        configure_azure_monitor()
    Agent.instrument_all()
