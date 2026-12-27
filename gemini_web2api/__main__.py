"""Entry point: python -m gemini_web2api"""
import argparse
import os

from .config import CONFIG, is_loopback_host, load_config, find_config
from .models import PUBLIC_MODELS
from .gemini import HAS_HTTPX
from .server import GeminiHandler, ThreadedServer
from . import __version__


def main():
    parser = argparse.ArgumentParser(description="Gemini Web to OpenAI API")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--config", type=str, default=None)
    parser.add_argument("--cookie-file", type=str, default=None)
    parser.add_argument("--proxy", type=str, default=None, help="HTTP proxy, e.g. http://127.0.0.1:7890")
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
