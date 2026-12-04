import os
import time

from fastapi import FastAPI
from openai import AsyncOpenAI
from pydantic import BaseModel
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

app = FastAPI()

# The normal OpenAI client. Only the address and the key point to the gateway.
gateway = AsyncOpenAI(
    base_url=os.environ["AI_GATEWAY_URL"] + "/default/models/openai/v1",
    api_key=os.environ["AI_GATEWAY_KEY"],
    max_retries=0,  # by default the client retries a 429, which would hide the limit
)

# Pydantic AI sends every model call through that client, so through the gateway.
agent = Agent(
    OpenAIChatModel("gpt-5-mini", provider=OpenAIProvider(openai_client=gateway)),  # the alias
    instructions="You are a support agent for an online shop. Answer in one short sentence.",
)

ORDERS = {"1001": "shipped, arrives tomorrow", "1002": "waiting for payment"}


@agent.tool_plain
def get_order_status(order_id: str) -> str:
    """Look up the status of an order by its number."""
    return ORDERS.get(order_id, "order not found")


class ChatRequest(BaseModel):
    message: str


@app.post("/api/chat")
async def chat(request: ChatRequest):
    start = time.perf_counter()
    try:
        run = await agent.run(request.message)
        result = {
            "status": 200,
            "answer": run.output,
            "model": run.response.model_name,  # the model that really answered
            "tokens": run.usage.total_tokens,
            "model_calls": run.usage.requests,  # one question can be several gateway requests
            "tool_calls": run.usage.tool_calls,
        }
    except ModelHTTPError as error:
        # The gateway or the model said no. Show it instead of failing, because that's what we want to see.
        result = {"status": error.status_code, "error": error.body}

    result["ms"] = round((time.perf_counter() - start) * 1000)
    return result
