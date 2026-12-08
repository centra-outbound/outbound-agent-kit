"""Minimal REST client for the gateway. Standard library only.

Configuration comes from the environment, never from a prompt or a file in
the repository:
  GATEWAY_URL      the gateway origin, for example https://gateway.example
  GATEWAY_API_KEY  a scoped API key (sk_...), kept in the runtime's secret store
"""
import json
import os
import urllib.error
import urllib.request


class GatewayUnavailable(Exception):
    """No answer from the gateway. The same call can be repeated safely with the same idempotency key."""


class Gateway:
    def __init__(self, url=None, api_key=None, timeout=70):
        self.url = (url or os.environ.get("GATEWAY_URL", "")).rstrip("/")
        self.api_key = api_key or os.environ.get("GATEWAY_API_KEY", "")
        self.timeout = timeout
        if not self.url or not self.api_key:
            raise RuntimeError("Set GATEWAY_URL and GATEWAY_API_KEY in the environment.")

    def call(self, tool, payload=None):
        """Runs one tool and returns its envelope (a dict with `status`)."""
        request = urllib.request.Request(
            f"{self.url}/api/v1/tools/{tool}",
            data=json.dumps(payload or {}).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            # Refusals (401, 402, 403, 429...) still carry an envelope.
            try:
                return json.loads(error.read().decode())
            except Exception:
                raise GatewayUnavailable(f"gateway answered {error.code}") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise GatewayUnavailable(str(error)) from error
