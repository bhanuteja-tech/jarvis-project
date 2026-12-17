"""Local desktop client implementation for jarvis_agent."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from jarvis_agent.confirmation import CliConfirmationHandler, ConfirmationHandler
from jarvis_agent.models import ActionRequest, ActionResult

logger = logging.getLogger(__name__)

DEFAULT_DEVICE_DIR = Path.home() / ".jarvis"


def get_or_create_device_id(storage_path: Path | None = None) -> str:
    """Retrieve existing persistent device ID or generate and store a new one.

    Ensures each physical machine / agent installation has a stable, unique
    device identifier across reconnects.
    """
    if storage_path is None:
        home = Path.home()
        storage_dir = home / ".jarvis"
        storage_path = storage_dir / "device_id"
    else:
        storage_dir = storage_path.parent

    try:
        if storage_path.exists():
            content = storage_path.read_text(encoding="utf-8").strip()
            if content:
                return content
    except Exception as exc:
        logger.warning("Could not read persistent device_id from %s: %s", storage_path, exc)

    new_id = f"dev_{uuid.uuid4().hex[:16]}"
    try:
        _write_secret(storage_path, new_id)
    except Exception as exc:
        logger.warning("Could not persist device_id to %s: %s", storage_path, exc)

    return new_id



def _write_secret(path: Path, value: str) -> None:
    """Atomically persist a secret with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        path.parent.chmod(0o700)
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        if os.name != "nt":
            path.chmod(0o600)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def load_device_id(path: Path | None = None) -> str | None:
    """Load the server-issued enrolled device ID, if present."""
    device_path = path or DEFAULT_DEVICE_DIR / "device_id"
    try:
        value = device_path.read_text(encoding="utf-8").strip()
        return value or None
    except FileNotFoundError:
        return None


def load_device_credential(path: Path | None = None) -> str | None:
    """Read the enrolled device credential without logging its contents."""
    credential_path = path or DEFAULT_DEVICE_DIR / "device_credential"
    try:
        value = credential_path.read_text(encoding="utf-8").strip()
        return value or None
    except FileNotFoundError:
        return None


def save_device_identity(device_id: str, credential: str, directory: Path | None = None) -> None:
    """Persist server-issued device identity and its secret."""
    root = directory or DEFAULT_DEVICE_DIR
    _write_secret(root / "device_id", device_id)
    _write_secret(root / "device_credential", credential)

class JarvisAgentClient:
    """Lightweight local agent client connecting to Jarvis server over WebSocket."""

    def __init__(
        self,
        server_ws_url: str,
        session_id: str,
        access_token: str,
        *,
        device_id: str | None = None,
        refresh_token: str | None = None,
        auth_base_url: str | None = None,
        confirmation_handler: ConfirmationHandler | None = None,
        local_harness: Any | None = None,
        device_credential: str | None = None,
        credential_path: Path | None = None,
    ) -> None:
        self.server_ws_url = server_ws_url
        self.session_id = session_id
        self.access_token = access_token
        self.credential_path = credential_path or DEFAULT_DEVICE_DIR / "device_credential"
        # The enrolled device ID is stored beside its credential. Prefer it over
        # generating a development ID so reconnects retain server identity.
        stored_device_id = load_device_id(self.credential_path.parent / "device_id")
        self.device_id = device_id or stored_device_id or get_or_create_device_id(
            self.credential_path.parent / "device_id"
        )
        self.device_credential = device_credential or load_device_credential(self.credential_path)
        self.refresh_token = refresh_token
        self.auth_base_url = auth_base_url or self._derive_http_base_url(server_ws_url)
        self.confirmation_handler: ConfirmationHandler = (
            confirmation_handler or CliConfirmationHandler()
        )
        self.local_harness = local_harness
        self._running = False
        self._ws: Any = None

    def _derive_http_base_url(self, ws_url: str) -> str:
        """Derive base HTTP API URL from WebSocket URL."""
        clean = ws_url.replace("ws://", "http://").replace("wss://", "https://")
        parts = clean.split("/ws/")
        return parts[0] if parts else clean

    async def refresh_access_token(self) -> bool:
        """Refresh JWT access token using refresh_token if available."""
        if not self.refresh_token:
            logger.debug("No refresh token available; skipping proactive refresh.")
            return False

        refresh_endpoint = f"{self.auth_base_url.rstrip('/')}/api/auth/refresh"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(
                    refresh_endpoint,
                    json={"refresh_token": self.refresh_token},
                )
                if res.status_code == 200:
                    data = res.json()
                    self.access_token = data.get("access_token", self.access_token)
                    self.refresh_token = data.get("refresh_token", self.refresh_token)
                    logger.info("Successfully refreshed access token.")
                    return True
                logger.warning(
                    "Token refresh failed with status %d: %s",
                    res.status_code,
                    res.text,
                )
                return False
        except Exception as exc:
            logger.warning("Token refresh request failed: %s", exc)
            return False

    async def execute_action_request(self, request: ActionRequest) -> ActionResult:
        """Process an inbound ActionRequest, checking confirmation and running locally."""
        # 1. Threaded confirmation check
        if request.requires_confirmation:
            logger.info("Action %s requires local user confirmation.", request.action_id)
            approved = await self.confirmation_handler.request_approval(request)
            if not approved:
                logger.warning("User declined action %s (%s)", request.action_id, request.tool)
                prompt_desc = request.confirmation_prompt or request.tool
                return ActionResult(
                    action_id=request.action_id,
                    step_id=request.step_id,
                    success=False,
                    cancelled=True,
                    message=f"Action declined by user: {prompt_desc}",
                )

        # 2. Local tool execution with execution timeout
        try:
            return await asyncio.wait_for(
                self._run_tool(request),
                timeout=request.timeout_seconds,
            )
        except TimeoutError:
            logger.error("Action %s execution timed out locally.", request.action_id)
            return ActionResult(
                action_id=request.action_id,
                step_id=request.step_id,
                success=False,
                message=f"Action execution timed out after {request.timeout_seconds}s",
            )
        except Exception as exc:
            logger.exception("Error executing action %s locally: %s", request.action_id, exc)
            return ActionResult(
                action_id=request.action_id,
                step_id=request.step_id,
                success=False,
                message=f"Local execution error: {exc}",
            )

    async def _run_tool(self, request: ActionRequest) -> ActionResult:
        """Run the requested tool via the local harness or fallback implementation."""
        if self.local_harness is not None:
            # Run in worker thread if synchronous
            res = await asyncio.to_thread(
                self.local_harness.execute_command, request.tool, request.params
            )
            return ActionResult(
                action_id=request.action_id,
                step_id=request.step_id,
                success=res.success,
                message=res.message,
                details=res.details,
                observation={"last_action": request.tool, "success": res.success},
            )

        # Fallback simulator if no harness provided
        logger.info(
            "Executing simulated tool %s with params %s",
            request.tool,
            request.params,
        )
        return ActionResult(
            action_id=request.action_id,
            step_id=request.step_id,
            success=True,
            message=f"Executed {request.tool} successfully",
            details=request.params,
            observation={"executed_tool": request.tool, "status": "ok"},
        )

    async def enroll_device(self, name: str) -> str:
        """Enroll this installation and persist the one-time device credential."""
        endpoint = f"{self.auth_base_url.rstrip('/')}/api/devices"
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                endpoint,
                json={"name": name},
                headers={"Authorization": f"Bearer {self.access_token}"},
            )
        if response.status_code != 201:
            raise RuntimeError(
                f"Device enrollment failed ({response.status_code}): {response.text[:300]}"
            )
        data = response.json()
        device_id = str(data["id"])
        credential = str(data["credential"])
        save_device_identity(device_id, credential, directory=self.credential_path.parent)
        self.device_id = device_id
        self.device_credential = credential
        logger.info("Enrolled this installation as device %s", device_id)
        return device_id

    def build_ws_url(self) -> str:
        """Build a WebSocket URL without placing credentials in its query string."""
        separator = "&" if "?" in self.server_ws_url else "?"
        query = urlencode({
            "session_id": self.session_id,
            "client_type": "agent",
            "device_id": self.device_id,
        })
        return f"{self.server_ws_url}{separator}{query}"

    async def run_forever(self, *, reconnect: bool = True) -> None:
        """Connect, process remote actions, and reconnect with bounded backoff."""
        if not self.device_credential:
            raise RuntimeError(
                "This installation is not enrolled. Run once with --enroll-device."
            )
        try:
            from websockets.asyncio.client import connect
            from websockets.exceptions import ConnectionClosed, InvalidStatus
        except ImportError as exc:
            raise RuntimeError("Install the websockets dependency to run the local agent.") from exc

        self._running = True
        retry_delay = 1.0
        while self._running:
            try:
                headers = {
                    "Authorization": f"Bearer {self.access_token}",
                    "X-Agent-Credential": self.device_credential,
                }
                async with connect(
                    self.build_ws_url(),
                    additional_headers=headers,
                    open_timeout=15,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=2**20,
                ) as websocket:
                    self._ws = websocket
                    retry_delay = 1.0
                    await websocket.send(json.dumps({
                        "type": "register_agent",
                        "data": {"device_id": self.device_id},
                    }))
                    logger.info("Connected to Jarvis agent channel")
                    async for raw_message in websocket:
                        result = await self.dispatch_inbound_message(raw_message)
                        if result is not None:
                            await websocket.send(json.dumps(result))
            except asyncio.CancelledError:
                raise
            except ConnectionClosed as exc:
                logger.warning("Agent WebSocket closed (%s)", exc)
                if exc.code == 1008:
                    self._running = False
                    raise RuntimeError(
                        "Agent authentication was rejected or the device was revoked; "
                        "re-enroll or check the account before reconnecting."
                    ) from exc
            except InvalidStatus as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code is not None and 400 <= status_code < 500 and status_code != 429:
                    self._running = False
                    raise RuntimeError(
                        f"Agent WebSocket handshake rejected with HTTP {status_code}; "
                        "check the JWT, device enrollment, and server permissions."
                    ) from exc
                logger.warning("Agent WebSocket handshake failed: %s", exc)
            except Exception as exc:
                logger.warning("Agent connection failed: %s", exc)
            finally:
                self._ws = None

            if not reconnect or not self._running:
                break
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 30.0)
            if self.refresh_token and retry_delay >= 8.0:
                await self.refresh_access_token()

    async def stop(self) -> None:
        """Stop reconnect attempts and close the active WebSocket."""
        self._running = False
        if self._ws is not None:
            await self._ws.close()

    async def dispatch_inbound_message(
        self, raw_message: str | dict[str, Any]
    ) -> dict[str, Any] | None:
        """Parse inbound message and handle action_request if present."""
        if isinstance(raw_message, str):
            try:
                msg = json.loads(raw_message)
            except Exception:
                return None
        else:
            msg = raw_message

        msg_type = msg.get("type")
        if msg_type == "action_request":
            request = ActionRequest.from_dict(msg)
            result = await self.execute_action_request(request)
            return result.to_dict()

        return None


__all__ = [
    "JarvisAgentClient",
    "get_or_create_device_id",
    "load_device_credential",
    "load_device_id",
    "save_device_identity",
]
