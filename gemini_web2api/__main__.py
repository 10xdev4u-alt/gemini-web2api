"""Entry point: python -m gemini_web2api"""
import argparse
import os
import urllib.parse
from pathlib import Path

from . import __version__
from .config import CONFIG, find_config, is_loopback_host, load_config
from .gemini import HAS_HTTPX
from .models import PUBLIC_MODELS
from .server import GeminiHandler, ThreadedServer

FIXTURE_NAMES = (
    "resp1.txt",
    "nort.txt",
    "fast_count.bin",
    "fast_long.bin",
    "think.bin",
    "blocked.txt",
)


def redact_proxy(proxy):
    """Drop credentials from a proxy URL, keeping scheme, host and port."""
    if not proxy:
        return "system env"
    try:
        parts = urllib.parse.urlsplit(proxy)
        if parts.username or parts.password:
            host = parts.hostname or ""
            if parts.port:
                host = f"{host}:{parts.port}"
            netloc = f"[redacted]@{host}"
            return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except ValueError:
        return "[redacted]"
    return proxy


def find_fixtures_dir():
    for candidate in (
        Path.cwd() / "tests" / "fixtures",
        Path(__file__).resolve().parent.parent / "tests" / "fixtures",
    ):
        if candidate.is_dir():
            return candidate
    return None


def check_fixtures(directory):
    """Parse every golden fixture with the wire parser; no network."""
    from .wire import parse_body

    results = []
    for name in FIXTURE_NAMES:
        path = directory / name
        if not path.is_file():
            results.append((name, False, "missing"))
            continue
        try:
            parsed = parse_body(path.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            results.append((name, False, f"{type(exc).__name__}: {exc}"))
            continue
        if not parsed.has_candidate:
            results.append((name, False, "no candidate"))
        else:
            results.append((name, True, f"state={parsed.state} served_model={parsed.served_model}"))
    return results


def run_doctor(config_path=None, fixtures_dir=None):
    """Print an offline configuration and fixture self-check. Returns 0 on success."""
    keys = CONFIG.get("api_keys") or []
    host = CONFIG.get("host", "")
    loopback = is_loopback_host(host)
    print("gemini-web2api doctor")
    print(f"  config file:   {config_path or 'defaults (no config file found)'}")
    print(f"  host:          {host} ({'loopback' if loopback else 'NON-loopback'})")
    print(f"  port:          {CONFIG.get('port')}")
    print(f"  api_keys:      {'set (' + str(len(keys)) + ' key(s))' if keys else 'NOT set'}")
    if keys and any(k == "sk-gemini" for k in keys):
        print("  warning:       api_keys contains the published example key 'sk-gemini'")
    if not keys and not loopback:
        print("  warning:       no api_keys on a non-loopback host; the server will refuse to start")
    print(f"  cookie_file:   {CONFIG.get('cookie_file') or 'none (anonymous)'}")
    print(f"  proxy:         {redact_proxy(CONFIG.get('proxy'))}")
    print(f"  streaming:     {'httpx (relay)' if HAS_HTTPX else 'urllib (buffered)'}")
    print(f"  default_model: {CONFIG.get('default_model')}")
    print(f"  cooldown_sec:  {CONFIG.get('throttle_cooldown_sec')}")
    directory = fixtures_dir or find_fixtures_dir()
    if directory is None:
        print("  fixtures:      NOT FOUND (expected tests/fixtures/ in the repo checkout)")
        return 1
    results = check_fixtures(directory)
    print(f"  fixtures:      {directory}")
    for name, ok, detail in results:
        print(f"    {'ok  ' if ok else 'FAIL'} {name}: {detail}")
    return 0 if all(ok for _, ok, _ in results) else 1


def main():
    parser = argparse.ArgumentParser(description="Gemini Web to OpenAI API")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--config", type=str, default=None)
    parser.add_argument("--cookie-file", type=str, default=None)
    parser.add_argument("--proxy", type=str, default=None, help="HTTP proxy, e.g. http://127.0.0.1:7890")
    parser.add_argument("--doctor", action="store_true", help="print config and fixture status, then exit")
    parser.add_argument("--version", action="version", version=f"gemini-web2api {__version__}")
    args = parser.parse_args()

    config_path = args.config or os.environ.get("GEMINI_WEB2API_CONFIG") or find_config()
    if config_path:
        load_config(config_path)

    if args.port:
        CONFIG["port"] = args.port
    if args.cookie_file:
        CONFIG["cookie_file"] = args.cookie_file
    if args.proxy:
        CONFIG["proxy"] = args.proxy

    if args.doctor:
        raise SystemExit(run_doctor(config_path))

    host = CONFIG["host"]
    keys = CONFIG.get("api_keys") or []
    if not keys and not is_loopback_host(host):
        raise SystemExit(
            "Refusing to start: api_keys is empty and host is not loopback. "
            "Set api_keys in config.json or bind 127.0.0.1."
        )
    if not keys:
        print("WARNING: api_keys is empty. The server is open to any client that can reach it.")
        print("         It is bound to loopback; do not expose it on a network.")
    elif any(k == "sk-gemini" for k in keys):
        print("WARNING: api_keys contains the published example key 'sk-gemini'. Replace it.")

    port = CONFIG["port"]
    server = ThreadedServer((host, port), GeminiHandler)
    print(f"gemini-web2api v{__version__}")
    print(f"  Listening: http://{host}:{port}")
    print(f"  Base URL:  http://{'localhost' if host in ('127.0.0.1', 'localhost') else host}:{port}/v1")
    print(f"  Models:    {', '.join(PUBLIC_MODELS.keys())} (one anonymous backend model)")
    print(f"  Auth:      {'api keys configured' if keys else 'DISABLED (open)'}")
    print(f"  Cookie:    {'yes' if CONFIG.get('cookie_file') else 'none (anonymous)'}")
    print(f"  Proxy:     {CONFIG.get('proxy') or 'system env'}")
    print(f"  Streaming: {'httpx (relay)' if HAS_HTTPX else 'urllib (buffered)'}")
    print(f"  Temporary: {'yes' if CONFIG.get('temporary_chats', False) else 'no'}")
    print()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        server.shutdown()


if __name__ == "__main__":
    main()
