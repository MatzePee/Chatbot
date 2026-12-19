"""Installation-wide provider selection and OpenAI-compatible request options."""
PROVIDERS = {"openrouter": "OpenRouter", "venice": "Venice AI"}
VENICE_BASE_URL = "https://api.venice.ai/api/v1"
VENICE_MODELS = {
    "openrouter_model": "venice_model",
    "classifier_model": "venice_classifier_model",
    "ppv_caption_model": "venice_ppv_caption_model",
    "memory_model": "venice_memory_model",
    "vision_model": "venice_vision_model",
    "openrouter_model_caption": "venice_model_caption",
    "openrouter_model_text": "venice_model_text",
    "openrouter_model_vision": "venice_model_vision",
    "openrouter_model_fallback": "venice_model_fallback",
}


def active_provider():
    from . import db
    return "venice" if db.get_setting("llm_provider", "openrouter") == "venice" else "openrouter"


def venice_payload(payload):
    options = dict(payload)
    options.pop("usage", None)
    reasoning = options.pop("reasoning", None) or {}
    options["venice_parameters"] = {
        "include_venice_system_prompt": False,
        "strip_thinking_response": reasoning.get("exclude", False),
    }
    if reasoning.get("effort") == "none":
        options["venice_parameters"]["disable_thinking"] = True
    return options
