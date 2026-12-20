"""Container probes without importing main, tasks or the database settings."""
import json
import os
import socket
import sys
from urllib.request import ProxyHandler, build_opener


def main():
    target = sys.argv[1]
    if target == "worker":
        from celery import Celery

        app = Celery("healthcheck", broker=os.environ["CELERY_BROKER_URL"])
        node = f"{os.environ['CELERY_WORKER_NAME']}@{socket.gethostname()}"
        try:
            replies = app.control.ping(destination=[node], timeout=5)
            if not any(reply.get(node, {}).get("ok") == "pong" for reply in replies):
                raise RuntimeError("Worker did not respond to PING")
        finally:
            app.close()
    elif target == "beat":
        from beat_health import check_heartbeat

        check_heartbeat()
    elif target == "api":
        port = os.environ.get("PROJECT_PORT", "8000")
        opener = build_opener(ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/health/live", timeout=5) as response:
            if response.status != 200:
                raise RuntimeError("Unexpected health status")
            payload = json.load(response)
            if payload.get("service") != "o3go-campaigner" or payload.get("status") != "ok":
                raise RuntimeError("Unexpected health response")
    else:
        raise ValueError("Unknown health probe")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Docker stores probe output; do not include credentials from exceptions.
        print("Healthcheck failed", file=sys.stderr)
        sys.exit(1)
