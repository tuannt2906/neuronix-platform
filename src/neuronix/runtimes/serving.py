"""Shared serving check for OpenAI-compatible engines."""

from neuronix.runtimes.domain import ServingCheck
from neuronix.runtimes.ports import ServingHttp


async def openai_models_check(http: ServingHttp, base_url: str, served_name: str) -> ServingCheck:
    """``GET /v1/models`` must answer 200 and list ``served_name``.

    This is the "model is loaded" signal for the OpenAI-compatible engines: a container can be
    running (and even pass its liveness probe) long before its weights are loaded.
    """
    try:
        result = await http.get(f"{base_url.rstrip('/')}/v1/models")
    except Exception as exc:
        return ServingCheck(False, f"unreachable: {type(exc).__name__}")
    if result.status != 200:
        return ServingCheck(False, f"/v1/models returned {result.status}")
    data = result.json.get("data", []) if isinstance(result.json, dict) else []
    names = {item.get("id") for item in data if isinstance(item, dict)}
    if served_name not in names:
        return ServingCheck(False, f"model {served_name!r} not listed yet")
    return ServingCheck(True)
