"""Model definitions and request-mode mapping.

Anonymous Gemini web traffic is served by one backend model regardless of the
mode requested (the response's ``inner[42]`` echoes "3.5 Flash-Lite" for every
mode). The MODE_CATEGORY integers below only select request modes; they are
not model choices. Only PUBLIC_MODELS is advertised to clients.
"""

PUBLIC_MODELS = {
    "gemini-web": {
        "mode": 1, "think": 4,
        "desc": "Anonymous Gemini web chat (single backend model; see README)",
    },
}

MODELS = {
    "gemini-web": {
        "mode": 1, "think": 4,
        "desc": "Anonymous Gemini web chat (single backend model; see README)",
    },
    "gemini-3.7-flash": {
        "mode": 1, "think": 4,
        "desc": "Legacy alias for gemini-web",
    },
    "gemini-3.6-flash": {
        "mode": 1, "think": 4,
        "desc": "Legacy alias for gemini-web",
    },
    "gemini-3.5-flash": {
        "mode": 1, "think": 4,
        "desc": "Legacy alias for gemini-web",
    },
    "gemini-3.5-flash-thinking": {
        "mode": 2, "think": 0,
        "desc": "Legacy alias (thinking mode; no reasoning trace is exposed)",
    },
    "gemini-3.1-pro": {
        "mode": 3, "think": 4,
        "desc": "Legacy alias (Pro mode; anonymous callers are served the same backend model)",
    },
    "gemini-3.1-pro-enhanced": {
        "mode": 3, "think": 4, "extra": {31: 2, 80: 3},
        "desc": "Legacy alias (experimental; anonymous callers are served the same backend model)",
    },
    "gemini-auto": {
        "mode": 4, "think": 4,
        "desc": "Legacy alias for gemini-web",
    },
    "gemini-3.5-flash-thinking-lite": {
        "mode": 5, "think": 0,
        "desc": "Legacy alias for gemini-web",
    },
    "gemini-flash-lite": {
        "mode": 6, "think": 4,
        "desc": "Legacy alias for gemini-web",
    },
}


def resolve_model(model_name, default: str = "gemini-web"):
    """Resolve a request model name to (name, mode_id, think_mode, error, extra_fields)."""
    if not isinstance(model_name, str):
        model_name = default
    think_override = None
    if "@think=" in model_name:
        model_name, think_str = model_name.rsplit("@think=", 1)
        try:
            think_override = int(think_str)
        except ValueError:
            return None, None, None, f"Invalid think level: {think_str}", None
    cfg = MODELS.get(model_name)
    if not cfg:
        from .gemini import log
        log(f"Unknown model '{model_name}', falling back to '{default}'")
        model_name = default
        cfg = MODELS.get(default, MODELS["gemini-web"])
    mode_id = cfg["mode"]
    think_mode = think_override if think_override is not None else cfg["think"]
    extra = cfg.get("extra")
    return model_name, mode_id, think_mode, None, extra
