"""
Shared application state and client factories.
"""

import asyncio
import json
import os
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .utils.logger import get_logger
from .utils.obs_client import OBSClient
from .utils.twitch_client import TwitchClient
from .utils.chat_listener import ChatListener
from .utils.twitch_auth import get_valid_token, TokenExpiredError
from .utils.chat_filter import get_chat_filter
from .utils.sse_server import start_sse_server, broadcast_message_sync, get_sse_server
from .utils.spam_filter import enable_spam_filter

logger = get_logger("app")

# Load ANTHROPIC_API_KEY from setenv.sh if not already set
if not os.getenv("ANTHROPIC_API_KEY"):
    setenv_path = Path(__file__).parent.parent / "setenv.sh"
    if setenv_path.exists():
        try:
            import subprocess
            result = subprocess.run(
                ["bash", "-c", f"source {setenv_path} && echo $ANTHROPIC_API_KEY"],
                capture_output=True,
                text=True,
                check=True
            )
            api_key = result.stdout.strip()
            if api_key:
                os.environ["ANTHROPIC_API_KEY"] = api_key
                logger.info("Loaded ANTHROPIC_API_KEY from setenv.sh")
        except Exception as e:
            logger.warning(f"Could not load ANTHROPIC_API_KEY from setenv.sh: {e}")

# Initialize FastMCP server
mcp = FastMCP(name="obs-twitch-mcp")


def _validate_env() -> list[str]:
    """Validate required environment variables. Returns list of missing vars."""
    missing = []
    if not os.getenv("TWITCH_CLIENT_ID"):
        missing.append("TWITCH_CLIENT_ID")
    if not os.getenv("TWITCH_CLIENT_SECRET"):
        missing.append("TWITCH_CLIENT_SECRET")
    if not os.getenv("TWITCH_CHANNEL"):
        missing.append("TWITCH_CHANNEL")
    return missing

# Global clients (initialized on first use)
_obs_client: OBSClient | None = None
_twitch_client: TwitchClient | None = None
_chat_listener: ChatListener | None = None

# Token file path
TOKEN_FILE = Path(__file__).parent.parent / ".twitch_token.json"


def _get_oauth_token() -> str:
    """Get OAuth token, auto-refreshing if expired."""
    client_id = os.getenv("TWITCH_CLIENT_ID", "")
    client_secret = os.getenv("TWITCH_CLIENT_SECRET", "")

    # Try auto-refresh first (preferred path)
    if client_id and client_secret:
        try:
            token = get_valid_token(client_id, client_secret)
            logger.debug("Got valid token via auto-refresh")
            return token
        except TokenExpiredError as e:
            # Token is expired AND refresh failed - don't use stale tokens!
            logger.error(f"Token expired and refresh failed: {e}")
            logger.error("Run: cd mcp-servers/obs-twitch-mcp && uv run python auth.py")
            # Return empty - caller will see the error
            return ""
        except Exception as e:
            logger.error(f"Token auto-refresh failed: {e}")
            # Don't fall back to stale tokens - they're known bad
            return ""

    # No client_secret - can't auto-refresh, warn about it
    if client_id and not client_secret:
        logger.warning("TWITCH_CLIENT_SECRET not set - token auto-refresh DISABLED")
        logger.warning("Set TWITCH_CLIENT_SECRET in setenv.sh for auto-refresh")

    # Try token file (only if we couldn't auto-refresh due to missing credentials)
    if TOKEN_FILE.exists():
        try:
            with open(TOKEN_FILE) as f:
                data = json.load(f)
                token = data.get("access_token", "")
                if token:
                    # Validate it before using
                    from .utils.twitch_auth import validate_token
                    if validate_token(token):
                        logger.info("Using validated token from file")
                        return token
                    else:
                        logger.warning("Token from file is invalid/expired")
        except Exception as e:
            logger.warning(f"Failed to read token file: {e}")

    # Last resort: environment variable
    env_token = os.getenv("TWITCH_OAUTH_TOKEN", "")
    if env_token:
        logger.info("Using token from TWITCH_OAUTH_TOKEN env var (may be stale)")
        return env_token

    logger.error("No OAuth token available - run: uv run python auth.py")
    return ""


def get_obs_client() -> OBSClient:
    """Get or create OBS client singleton."""
    global _obs_client
    if _obs_client is None:
        _obs_client = OBSClient(
            host=os.getenv("OBS_WEBSOCKET_HOST", "localhost"),
            port=int(os.getenv("OBS_WEBSOCKET_PORT", "4455")),
            password=os.getenv("OBS_WEBSOCKET_PASSWORD", ""),
        )
    return _obs_client


def refresh_obs_client() -> OBSClient:
    """Force reconnect OBS websocket client."""
    global _obs_client
    if _obs_client is not None:
        try:
            _obs_client._client.disconnect()
        except Exception:
            pass
        _obs_client._client = None
    else:
        _obs_client = None
    return get_obs_client()


def get_twitch_client() -> TwitchClient:
    """Get or create Twitch client singleton."""
    global _twitch_client
    if _twitch_client is None:
        _twitch_client = TwitchClient(
            client_id=os.getenv("TWITCH_CLIENT_ID", ""),
            client_secret=os.getenv("TWITCH_CLIENT_SECRET", ""),
            oauth_token=_get_oauth_token(),
            channel=os.getenv("TWITCH_CHANNEL", ""),
        )
    return _twitch_client


def refresh_twitch_client(token: str = "") -> TwitchClient:
    """Force refresh of Twitch client (e.g., after token update).

    Args:
        token: If provided, use this token directly instead of re-discovering.
               This avoids redundant refresh calls when the caller already has
               a fresh token.
    """
    global _twitch_client, _chat_listener

    # Stop existing listener
    if _chat_listener and _chat_listener.is_running:
        _chat_listener.stop()
        _chat_listener = None

    _twitch_client = None

    if token:
        # Use the provided token directly - skip re-discovery
        _twitch_client = TwitchClient(
            client_id=os.getenv("TWITCH_CLIENT_ID", ""),
            client_secret=os.getenv("TWITCH_CLIENT_SECRET", ""),
            oauth_token=token,
            channel=os.getenv("TWITCH_CHANNEL", ""),
        )
        client = _twitch_client
    else:
        client = get_twitch_client()

    # Restart listener with the same token
    start_chat_listener(token=token)

    return client


def get_chat_listener() -> ChatListener | None:
    """Get the chat listener instance."""
    return _chat_listener


def _create_sse_handler():
    """Create a handler that forwards filtered messages to SSE clients."""
    chat_filter = get_chat_filter()

    def handler(msg):
        """Forward chat message to SSE server if it passes filters."""
        logger.debug(f"SSE handler got message from {msg.username}: {msg.message[:50]}")
        # Convert ChatMessage to dict
        msg_dict = {
            "username": msg.username,
            "message": msg.message,
            "is_mod": msg.is_mod,
            "is_subscriber": msg.is_subscriber,
            "is_broadcaster": msg.username.lower() == os.getenv("TWITCH_CHANNEL", "").lower(),
        }

        # Apply filters
        filtered = chat_filter.process(msg_dict)
        if filtered:
            logger.debug(f"SSE handler broadcasting filtered message from {msg.username}")
            broadcast_message_sync(filtered)
        else:
            logger.debug(f"SSE handler: message from {msg.username} was filtered out")

    return handler


def start_chat_listener(token: str = "") -> ChatListener:
    """Start the background chat listener.

    Args:
        token: If provided, use this token directly instead of re-discovering.
    """
    global _chat_listener

    if _chat_listener and _chat_listener.is_running:
        return _chat_listener

    channel = os.getenv("TWITCH_CHANNEL", "")
    if not token:
        token = _get_oauth_token()

    if not channel or not token:
        raise ValueError("TWITCH_CHANNEL and OAuth token required for chat listener")

    _chat_listener = ChatListener(
        channel=channel,
        oauth_token=token,
    )

    # Add SSE broadcast handler
    _chat_listener.add_handler(_create_sse_handler())

    # Add spam filter handler (auto-bans spammers)
    def ban_callback(username: str, reason: str):
        """Ban a user via Twitch API."""
        try:
            twitch = get_twitch_client()
            twitch.ban_user(username, reason)
            logger.info(f"Spam filter banned {username}: {reason}")
        except Exception as e:
            logger.error(f"Spam filter failed to ban {username}: {e}")

    spam_filter = enable_spam_filter(ban_callback)
    _chat_listener.add_handler(spam_filter.handle_message)
    logger.info("Spam filter enabled - will auto-ban accounts posting spam")

    # Auto-dispatch chat commands (including !ask for AI chat)
    import threading

    from pathlib import Path as _Path
    _cmd_log_path = _Path(__file__).resolve().parents[1] / "logs" / "commands.log"

    def _cmd_log(line: str) -> None:
        """Append to logs/commands.log. Server stderr is only captured at
        startup, so without this a failed reply leaves no trace at all."""
        try:
            _cmd_log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(_cmd_log_path, "a") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
        except Exception:
            pass

    def command_handler(msg):
        """Auto-handle !commands from chat. Runs slow commands in a thread."""
        text = msg.message.strip()
        if not text.startswith("!"):
            return
        try:
            from .tools.commands import _commands, _check_cooldown
            parts = text[1:].split(maxsplit=1)
            command_name = parts[0].lower() if parts else ""
            args = parts[1] if len(parts) > 1 else ""

            command = _commands.get(command_name)
            if not command or not command.enabled:
                _cmd_log(f"ignored !{command_name} from {msg.username} (unknown or disabled)")
                return

            if not _check_cooldown(msg.username, command.name, command.cooldown_seconds):
                _cmd_log(f"cooldown !{command_name} from {msg.username}")
                return

            def _run_command():
                try:
                    _cmd_log(f"dispatch !{command_name} from {msg.username}")
                    response = command.handler(msg.username, args)
                    if not response:
                        _cmd_log(f"no response for !{command_name}")
                        return
                    # Same path as the twitch_send_message tool, which is known
                    # to post. Fall back to the listener socket if it fails.
                    try:
                        get_twitch_client().send_chat_message(response)
                        _cmd_log(f"sent (twitch client) !{command_name}: {response[:80]}")
                    except Exception as send_err:
                        _cmd_log(f"twitch client send failed: {send_err!r}; trying listener")
                        if _chat_listener and _chat_listener.is_running:
                            _chat_listener.send_message(response)
                            _cmd_log(f"sent (listener) !{command_name}")
                except Exception as e:
                    _cmd_log(f"handler error !{command_name}: {e!r}")
                    logger.warning(f"Command handler error: {e}", exc_info=True)

            threading.Thread(target=_run_command, daemon=True).start()
        except Exception as e:
            _cmd_log(f"dispatch error: {e!r}")
            logger.warning(f"Command dispatch error: {e}", exc_info=True)

    _chat_listener.add_handler(command_handler)
    logger.info("Chat command auto-dispatch enabled")

    # Wire up token refresh callback: when TwitchClient refreshes its token,
    # the ChatListener automatically reconnects with the new token
    twitch = get_twitch_client()
    twitch._on_token_refresh = _chat_listener.reconnect_with_token

    _chat_listener.start()
    return _chat_listener


def stop_chat_listener() -> None:
    """Stop the background chat listener."""
    global _chat_listener
    if _chat_listener:
        _chat_listener.stop()
        _chat_listener = None


# Auto-start chat listener and SSE server when module loads
def _auto_start_services():
    """Try to auto-start the chat listener and SSE server in background thread."""
    def _startup_worker():
        """Worker thread that handles potentially slow startup operations."""
        # Validate env vars first
        missing = _validate_env()
        if missing:
            logger.warning(f"Missing env vars (run 'source setenv.sh'): {', '.join(missing)}")
            logger.warning("Services not started due to missing configuration")
            return

        # Start SSE server for chat overlay
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(start_sse_server())
            # Keep the loop running in a thread for SSE
            def run_loop():
                loop.run_forever()
            sse_thread = threading.Thread(target=run_loop, daemon=True)
            sse_thread.start()
            logger.info("SSE server auto-started successfully")
        except Exception as e:
            logger.warning(f"Could not auto-start SSE server: {e}")

        # Start chat listener (may block on IRC connection with 8s timeout)
        try:
            start_chat_listener()
            logger.info("Chat listener auto-started successfully")
        except Exception as e:
            logger.error(f"Could not auto-start chat listener: {e}")

    # Run all startup in a background daemon thread
    # This ensures MCP tools are never blocked by startup
    import threading
    startup_thread = threading.Thread(target=_startup_worker, daemon=True, name="mcp-auto-start")
    startup_thread.start()
    logger.debug("Auto-start services initiated in background thread")


# Start auto-start immediately (no delay needed since it's non-blocking now)
_auto_start_services()
