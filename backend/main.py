import os
import time

from fastapi import FastAPI
from openai import APIStatusError, OpenAI
from pydantic import BaseModel

app = FastAPI()

# The normal OpenAI client. Only the address and the key point to the gateway.
gateway = OpenAI(
    base_url=os.environ["AI_GATEWAY_URL"] + "/default/models/openai/v1",
    api_key=os.environ["AI_GATEWAY_KEY"],
    max_retries=0,  # by default the client retries a 429, which would hide the limit
)


class ChatRequest(BaseModel):
    message: str


@app.post("/api/chat")
def chat(request: ChatRequest):
    start = time.perf_counter()
    try:
        reply = gateway.chat.completions.create(
            model="gpt-5-mini",  # the alias, not the deployment
            messages=[{"role": "user", "content": request.message}],
        )
        result = {
            "status": 200,
            "answer": reply.choices[0].message.content,
            "model": reply.model,  # the model that really answered
            "tokens": reply.usage.total_tokens,
        }
    except APIStatusError as error:
        # The gateway or the model said no. Show it instead of failing, because that's what we want to see.
        result = {"status": error.status_code, "error": error.response.text}

    result["ms"] = round((time.perf_counter() - start) * 1000)
    return result
