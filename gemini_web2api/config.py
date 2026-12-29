"""Configuration management."""
import json
import os

DEFAULT_CONFIG = {
    "port": 8081,
    "host": "127.0.0.1",
    "retry_attempts": 3,
    "retry_delay_sec": 2,
    "request_timeout_sec": 180,
    "gemini_bl": "boq_gemini-web-uiserver_20261218.13_p0",
    "auth_user": None,
    "xsrf_token": None,
    "default_model": "gemini-web",
    "log_requests": True,
    "cookie_file": None,
    "proxy": None,
    "api_keys": [],
    "temporary_chats": False,
    "conversation_continuity": False,  # opt-in, inferred wire shape (unverified live)
    "continuity_max_entries": 256,
    "continuity_ttl_sec": 1800,
    "cors_origins": [],
    "max_body_bytes": 10 * 1024 * 1024,
    "max_image_bytes": 5 * 1024 * 1024,
    "throttle_cooldown_sec": 420,
}

CONFIG = dict(DEFAULT_CONFIG)

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def is_loopback_host(host: str) -> bool:
    return (host or "").strip().lower() in LOOPBACK_HOSTS


def load_config(path: str = None):
    """Load config from JSON file."""
    if path and os.path.exists(path):
        try:
            with open(path) as f:
                CONFIG.update(json.load(f))
        except PermissionError:
            raise SystemExit(
                f"Cannot read config file {path}: permission denied. "
                "In the container the image runs as UID 10001, so a host file "
                "mounted with mode 0600 owned by another UID is unreadable. "
                "Grant that UID read access, e.g. `sudo chown 10001:10001 config.json` "
                "or `sudo setfacl -m u:10001:r config.json`."
            )
    return CONFIG


def find_config():
    """Search for config file in standard locations."""
    for p in ["./config.json", os.path.expanduser("~/.config/gemini-web2api/config.json")]:
        if os.path.exists(p):
            return p
    return None
