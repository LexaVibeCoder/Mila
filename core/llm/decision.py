"""Client for the configured Decisions API."""

from config import settings
from Mila_observatory.runtime import runtime_config


def decision_model_config() -> dict | None:
    """Return the configured model when its credentials are available."""
    config = runtime_config.get_model_section("decision_llm")
    if config["model"].strip() and settings.DECISION_API_KEY.strip():
        return config
    return None


async def decide_choice(client, config, state, question, instructions, criteria, *, usage=None) -> str:
    """Ask one choice question and validate the returned choice."""
    base = config["api_base"].strip().rstrip("/")
    if not base or base == "https://openrouter.ai/api/v1":
        base = "https://openrouter.ai/api/alpha"
    response = await client.post(
        f"{base}/decisions",
        headers={"Authorization": f"Bearer {settings.DECISION_API_KEY.strip()}"},
        json={
            "model": config["model"].strip(),
            "state": state,
            "questions": {question: {
                "type": "choice", "instructions": instructions, "criteria": criteria,
            }},
        },
    )
    response.raise_for_status()
    data = response.json()
    if usage is not None:
        usage(data.get("usage") or {})
    answer = data["answers"][question]
    if answer.get("type") != "choice" or answer.get("choice") not in criteria:
        raise ValueError("Invalid Decisions API choice")
    return answer["choice"]
