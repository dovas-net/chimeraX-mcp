"""REST communication layer for ChimeraX MCP server.

Handles auto-discovery of running ChimeraX instances, optional auto-launch
as a background daemon, and the core run_chimerax_command() function.
"""

import logging
import os
import sys
import asyncio
import socket
import time
import subprocess
import shutil
from typing import Optional

import aiohttp

from chimerax_mcp.docs import (
    _candidate_installation_directories,
    _find_chimerax_installation_directory,
)
from chimerax_mcp.formatting import add_error_hints

logger = logging.getLogger("chimerax_mcp.rest")


# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

CHIMERAX_HOST = 'localhost'
DEFAULT_CHIMERAX_PORT = int(os.environ.get("CHIMERAX_PORT", "8080"))
DEFAULT_TIMEOUT = int(os.environ.get("CHIMERAX_TIMEOUT", "60"))
CHIMERAX_PATH_OVERRIDE = os.environ.get("CHIMERAX_PATH")
DEBUG = os.environ.get("CHIMERAX_DEBUG", "").lower() in ("1", "true", "yes")

if DEBUG:
    logging.basicConfig(level=logging.DEBUG)
    logger.setLevel(logging.DEBUG)

_instances: dict[int, dict] = {}          # port -> instance info
_default_port: int = DEFAULT_CHIMERAX_PORT
_session: Optional[aiohttp.ClientSession] = None
_launch_lock = asyncio.Lock()


def _validate_port(port: int) -> None:
    if not 1 <= port <= 65535:
        raise ValueError(f"ChimeraX port must be between 1 and 65535, got {port}")


def _unique_ports(ports: list[int]) -> list[int]:
    """Return ports in their original order with duplicates removed."""
    return list(dict.fromkeys(ports))


def _remember_instance(port: int, *, promote: bool = False, **info) -> None:
    """Merge instance metadata and optionally promote the port as default."""
    global _default_port

    instance = _instances.get(port, {"port": port})
    for key, value in info.items():
        if value is not None:
            instance[key] = value
    _instances[port] = instance

    if promote:
        _default_port = port


async def _probe_running_ports(ports: list[int]) -> dict[int, bool]:
    """Probe candidate ports concurrently and return their reachability."""
    unique_ports = _unique_ports(ports)
    results = await asyncio.gather(
        *(is_chimerax_running(port) for port in unique_ports),
        return_exceptions=True,
    )

    statuses: dict[int, bool] = {}
    for port, result in zip(unique_ports, results):
        statuses[port] = result is True
    return statuses


# ---------------------------------------------------------------------------
# 1. find_chimerax_executable
# ---------------------------------------------------------------------------

def find_chimerax_executable() -> Optional[str]:
    """Return the path to the ChimeraX executable, or None if not found."""
    if CHIMERAX_PATH_OVERRIDE:
        valid_names = {"chimerax", "chimerax.exe"}
        basename = os.path.basename(CHIMERAX_PATH_OVERRIDE).lower()
        if basename not in valid_names:
            logger.warning(
                "CHIMERAX_PATH=%s rejected: filename must be one of %s",
                CHIMERAX_PATH_OVERRIDE, sorted(valid_names),
            )
        elif os.path.isfile(CHIMERAX_PATH_OVERRIDE) and os.access(CHIMERAX_PATH_OVERRIDE, os.X_OK):
            logger.debug("Using CHIMERAX_PATH override: %s", CHIMERAX_PATH_OVERRIDE)
            return CHIMERAX_PATH_OVERRIDE
        else:
            logger.warning("CHIMERAX_PATH=%s does not exist or is not executable", CHIMERAX_PATH_OVERRIDE)

    for exe_name in ("ChimeraX", "chimerax", "ChimeraX.exe"):
        resolved = shutil.which(exe_name)
        if resolved:
            logger.debug("Found ChimeraX executable on PATH: %s", resolved)
            return resolved

    install_dir = _find_chimerax_installation_directory()
    install_dirs: list[str] = []
    if install_dir is not None:
        install_dirs.append(install_dir)
    install_dirs.extend(
        candidate for candidate in _candidate_installation_directories()
        if candidate not in install_dirs
    )

    for install_dir in install_dirs:
        if sys.platform == 'darwin':
            candidates = [os.path.join(install_dir, 'Contents', 'MacOS', 'ChimeraX')]
        elif sys.platform == 'win32':
            candidates = [
                os.path.join(install_dir, 'bin', 'ChimeraX.exe'),
                os.path.join(install_dir, 'ChimeraX.exe'),
            ]
        else:
            candidates = [
                os.path.join(install_dir, 'bin', 'ChimeraX'),
                os.path.join(install_dir, 'bin', 'chimerax'),
                os.path.join(install_dir, 'ChimeraX'),
            ]

        for exe in candidates:
            if os.path.exists(exe):
                logger.debug("Found ChimeraX executable: %s", exe)
                return exe

    logger.debug("No ChimeraX executable found via override, PATH, or common install locations")
    return None


# ---------------------------------------------------------------------------
# 2. find_available_port
# ---------------------------------------------------------------------------

def find_available_port(start_port: int = 8080) -> int:
    """Find the first available TCP port starting at start_port (up to +100)."""
    _validate_port(start_port)
    last_port = min(start_port + 99, 65535)
    for port in range(start_port, last_port + 1):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
                sock.bind(('localhost', port))
            return port
        except OSError:
            continue
    raise RuntimeError(f"No available port found in range {start_port}-{last_port}")


# ---------------------------------------------------------------------------
# 3. get_chimerax_url
# ---------------------------------------------------------------------------

def get_chimerax_url(port: Optional[int] = None) -> str:
    """Return the base URL for the ChimeraX REST server."""
    if port is None:
        port = _default_port
    _validate_port(port)
    return f"http://{CHIMERAX_HOST}:{port}"


# ---------------------------------------------------------------------------
# 4. get_session
# ---------------------------------------------------------------------------

async def get_session() -> aiohttp.ClientSession:
    """Return the shared aiohttp ClientSession, creating it if necessary."""
    global _session
    if _session is not None and not _session.closed:
        # Verify the session belongs to the current event loop
        try:
            current_loop = asyncio.get_running_loop()
            connector = _session.connector
            if connector is not None and hasattr(connector, '_loop') and connector._loop is not current_loop:
                # Stale session from a different event loop — discard without closing
                # (closing would fail on the wrong loop)
                _session = None
            else:
                return _session
        except RuntimeError:
            _session = None
    elif _session is not None and _session.closed:
        _session = None
    _session = aiohttp.ClientSession()
    return _session


# ---------------------------------------------------------------------------
# 5. is_chimerax_running
# ---------------------------------------------------------------------------

class _UnexpectedResponse(Exception):
    """The port answered, but not like a ChimeraX REST server in JSON mode."""


async def _verify_endpoint(session: aiohttp.ClientSession, port: int, timeout: aiohttp.ClientTimeout) -> None:
    """Check the static command page without running anything in the session."""
    url = f"{get_chimerax_url(port)}/cmdline.html"
    async with session.get(url, timeout=timeout, allow_redirects=False) as resp:
        if resp.status != 200:
            raise _UnexpectedResponse(f"HTTP {resp.status}")
        # Other local web apps commonly return their home page for every URL.
        # The title in ChimeraX's bundled cmdline.html still uses 'Chimera'.
        page = (await resp.read()).lower()
        if not (b"chimera web command line" in page or b"chimerax web command line" in page):
            raise _UnexpectedResponse("unrecognized command page")


async def is_chimerax_running(port: Optional[int] = None) -> bool:
    """Return True if a ChimeraX REST server is reachable on the given port."""
    if port is None:
        port = _default_port
    _validate_port(port)
    try:
        await _verify_endpoint(await get_session(), port, aiohttp.ClientTimeout(total=1))
        return True
    except (aiohttp.ClientError, asyncio.TimeoutError, _UnexpectedResponse):
        return False


# ---------------------------------------------------------------------------
# 6. list_running_instances
# ---------------------------------------------------------------------------

async def list_running_instances() -> dict:
    """Return a dict of all detected running ChimeraX REST instances."""
    running: dict = {}

    statuses = await _probe_running_ports(_candidate_ports())
    for port, reachable in statuses.items():
        if reachable:
            if port not in _instances:
                _remember_instance(port, auto_discovered=True)
            running[port] = _instances[port]

    return running


# ---------------------------------------------------------------------------
# 7. start_chimerax_daemon
# ---------------------------------------------------------------------------

def start_chimerax_daemon(port: int) -> bool:
    """Launch ChimeraX detached from this process with REST enabled.

    The child gets its own session/process group and /dev/null for stdio:
    our stdout is the MCP JSON-RPC channel, so ChimeraX must never inherit it.
    subprocess is used rather than a hand-rolled double fork because forking
    the running asyncio process is unsafe, and a failed exec in a forked child
    would otherwise return into a duplicate copy of this server.
    """
    chimerax_path = find_chimerax_executable()
    if chimerax_path is None:
        return False

    cmd_args = [
        chimerax_path,
        "--cmd",
        f"remotecontrol rest start port {port} json true log true",
    ]
    popen_kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == 'win32':
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        popen_kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    try:
        subprocess.Popen(cmd_args, **popen_kwargs)
    except OSError as exc:
        logger.error("Failed to launch ChimeraX (%s): %s", chimerax_path, exc)
        return False
    return True


# ---------------------------------------------------------------------------
# 8. start_chimerax
# ---------------------------------------------------------------------------

async def start_chimerax(
    port: Optional[int] = None,
    session_name: Optional[str] = None,
    force_new: bool = False,
) -> tuple[bool, int]:
    """Start a ChimeraX instance with REST enabled.

    Returns (success, actual_port).
    """
    if port is None:
        port = _default_port
    _validate_port(port)

    # Serialize port allocation through readiness. Concurrent first tool calls
    # must re-check for an instance after the previous launch completes.
    async with _launch_lock:
        return await _start_chimerax(port, session_name, force_new)


async def _start_chimerax(port: int, session_name: Optional[str], force_new: bool) -> tuple[bool, int]:
    # Reuse an existing instance unless the caller explicitly wants a new one.
    # (With force_new, find_available_port below skips ports already bound by
    # a running ChimeraX, so a genuinely new instance is launched.)
    if not force_new:
        if port == _default_port:
            found, existing_port = await check_existing_rest_server()
            if found:
                if existing_port not in _instances:
                    _remember_instance(existing_port, auto_discovered=True)
                return True, existing_port
        elif await is_chimerax_running(port):
            _remember_instance(port)
            return True, port

    if find_chimerax_executable() is None:
        return False, port

    # Choose an available port if the requested one is in use
    actual_port = find_available_port(port)

    if not start_chimerax_daemon(actual_port):
        return False, actual_port

    # Wait up to 30 seconds
    logger.info("Waiting for ChimeraX to start on port %d...", actual_port)
    started_at = time.time()
    start_time = time.monotonic()
    last_progress = start_time
    while time.monotonic() - start_time < 30:
        if await is_chimerax_running(actual_port):
            _instances.pop(actual_port, None)
            _remember_instance(actual_port, session_name=session_name, started_at=started_at)
            logger.info("ChimeraX ready on port %d (%.1fs)", actual_port, time.monotonic() - start_time)
            return True, actual_port
        now = time.monotonic()
        if now - last_progress >= 5:
            elapsed = int(now - start_time)
            logger.debug("Still waiting for ChimeraX on port %d... (%ds)", actual_port, elapsed)
            last_progress = now
        await asyncio.sleep(0.5)

    logger.error("ChimeraX failed to start on port %d within 30s", actual_port)
    return False, actual_port


# ---------------------------------------------------------------------------
# 9. check_existing_rest_server
# ---------------------------------------------------------------------------

_COMMON_PORTS = (*range(8080, 8090), 7955, 9000)


def _candidate_ports() -> list[int]:
    """Ports worth probing, most preferred first: default, known, common."""
    return _unique_ports([
        _default_port,
        *list(_instances.keys()),
        DEFAULT_CHIMERAX_PORT,
        *_COMMON_PORTS,
    ])


async def _find_running_port(exclude: Optional[int] = None) -> Optional[int]:
    """Return the most preferred reachable ChimeraX port, or None."""
    candidates = [port for port in _candidate_ports() if port != exclude]
    statuses = await _probe_running_ports(candidates)
    for port in candidates:
        if statuses.get(port):
            return port
    return None


async def check_existing_rest_server() -> tuple[bool, int]:
    """Scan for an already-running ChimeraX REST server on common ports."""
    port = await _find_running_port()
    if port is None:
        return False, _default_port
    return True, port


# ---------------------------------------------------------------------------
# 10. find_best_chimerax_instance
# ---------------------------------------------------------------------------

async def find_best_chimerax_instance() -> int:
    """Return the port of the best available ChimeraX instance.

    Checks the default port first, then known and common alternatives.
    Falls back to the default port when nothing is reachable.
    """
    port = await _find_running_port()
    return _default_port if port is None else port


# ---------------------------------------------------------------------------
# 11. _execute_command_request
# ---------------------------------------------------------------------------

def _unexpected_response_message(port: int, detail: str) -> str:
    return (
        f"Port {port} answered, but not as a ChimeraX REST server in JSON mode "
        f"({detail}). The command may have run. Check the ChimeraX log before retrying.\n"
        "→ If this is ChimeraX, restart its REST server in JSON mode by running in "
        f"ChimeraX: remotecontrol rest stop; remotecontrol rest start port {port} json true\n"
        "→ If another program owns this port, start ChimeraX on a different port "
        "(start_new_chimerax_session) or set CHIMERAX_PORT"
    )


async def _execute_command_request(
    session: aiohttp.ClientSession,
    url: str,
    command: str,
    timeout: aiohttp.ClientTimeout,
) -> dict:
    """Send the same multipart POST as the ChimeraX web command line.

    A command can change state. Unlike a GET, aiohttp will not automatically
    retry a POST on disconnect. The command also stays out of the URL.
    """
    form = aiohttp.FormData()
    form.add_field("command", command, content_type="text/plain; charset=utf-8")
    async with session.post(url, data=form, timeout=timeout, allow_redirects=False) as resp:
        if resp.status != 200:
            raise _UnexpectedResponse(f"HTTP {resp.status}")
        try:
            # content_type=None: parse by content, not header, so a text/plain
            # reply (REST started without `json true`) is reported clearly below.
            data = await resp.json(content_type=None)
        except ValueError:
            data = None
    if not (
        isinstance(data, dict)
        and isinstance(data.get("json values"), list)
        and isinstance(data.get("python values"), list)
        and isinstance(data.get("log messages"), dict)
    ):
        raise _UnexpectedResponse("missing or invalid ChimeraX JSON fields")

    # Handle ChimeraX error response
    error = data.get('error')
    if error:
        error_type = error.get('type', 'Error') if isinstance(error, dict) else 'Error'
        error_msg = error.get('message', str(error)) if isinstance(error, dict) else str(error)
        hint_message = add_error_hints(error_type, error_msg, command)
        raise RuntimeError(hint_message)

    return {
        'return_values': data.get('python values', []),
        'json_values': data.get('json values', []),
        'logs': data.get('log messages', {}),
    }


# ---------------------------------------------------------------------------
# 12. run_chimerax_command
# ---------------------------------------------------------------------------

async def run_chimerax_command(
    command: str,
    port: Optional[int] = None,
    timeout: Optional[int] = None,
) -> dict:
    """Run a ChimeraX command via REST, auto-launching if needed.

    Args:
        command: ChimeraX command string.
        port: REST server port (auto-discovers if None).
        timeout: Command timeout in seconds (uses DEFAULT_TIMEOUT if None).

    Returns a dict with keys: return_values, json_values, logs.

    Verify a new endpoint before sending commands. Reuse known ports directly
    because a probe would queue behind any in-flight command. Only discover
    alternatives if the original command could not have reached ChimeraX.
    An explicit port never falls back, launches, or changes the default.
    """
    explicit_port = port is not None
    if port is None:
        port = _default_port
    _validate_port(port)
    if timeout is None:
        timeout = DEFAULT_TIMEOUT
    if timeout <= 0:
        raise ValueError("ChimeraX timeout must be positive")
    if not command.strip():
        raise ValueError("ChimeraX command cannot be empty")

    session = await get_session()
    aio_timeout = aiohttp.ClientTimeout(total=timeout)

    async def send(target: int) -> dict:
        url = f"{get_chimerax_url(target)}/run"
        logger.debug("Running command on port %d: %s (timeout=%ds)", target, command, timeout)
        try:
            result = await _execute_command_request(session, url, command, aio_timeout)
        except _UnexpectedResponse as exc:
            _instances.pop(target, None)
            raise RuntimeError(_unexpected_response_message(target, str(exc))) from None
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"ChimeraX on port {target} did not respond within {timeout}s "
                f"to: {command[:200]}\n"
                "→ The command may still be running inside ChimeraX. Check its log "
                "before retrying.\n"
                "→ Raise CHIMERAX_TIMEOUT for long-running commands"
            ) from None
        except aiohttp.ClientConnectorError:
            # Connection establishment failed before any command was sent.
            raise
        except aiohttp.ClientError as exc:
            _instances.pop(target, None)
            raise RuntimeError(
                f"Lost the response from ChimeraX on port {target} ({exc}). "
                "The command may have run. Check the ChimeraX log before retrying."
            ) from None
        # A concurrent set_default_session must take precedence.
        _remember_instance(target, promote=not explicit_port and port == _default_port)
        return result

    failure = None
    try:
        if port not in _instances:
            await _verify_endpoint(session, port, aio_timeout)
        return await send(port)
    except aiohttp.ClientConnectorError:
        _instances.pop(port, None)
        if explicit_port:
            raise RuntimeError(
                f"Cannot connect to ChimeraX on port {port}. "
                "Use list_chimerax_instances() to find an active session."
            ) from None
    except _UnexpectedResponse as exc:
        # Only the static page check can reach this handler. A malformed
        # /run response is final, since the command may have been executed.
        failure = f"Port {port} did not serve the ChimeraX command page ({exc})."
        if explicit_port:
            raise RuntimeError(failure) from None
    except asyncio.TimeoutError:
        raise RuntimeError(
            f"ChimeraX on port {port} did not respond within {timeout}s "
            "during verification. No command was sent. Check CHIMERAX_TIMEOUT."
        ) from None

    alternative = await _find_running_port(exclude=port)
    if alternative is not None:
        logger.info("Port %d unavailable, using ChimeraX on port %d", port, alternative)
        return await send(alternative)
    if failure:
        raise RuntimeError(f"{failure} Set CHIMERAX_PORT or use start_new_chimerax_session().")

    if find_chimerax_executable() is None:
        raise RuntimeError(
            f"Cannot connect to ChimeraX on port {port} and no ChimeraX "
            "executable was found. Please start ChimeraX manually, or set "
            "CHIMERAX_PATH to the ChimeraX executable."
        )
    success, actual_port = await start_chimerax(port=port)
    if not success:
        raise RuntimeError(
            f"Cannot connect to ChimeraX on port {port} and failed to start "
            "a new instance automatically."
        )
    return await send(actual_port)


# ---------------------------------------------------------------------------
# 13. parse_info_json
# ---------------------------------------------------------------------------

def parse_info_json(result: dict) -> list[dict]:
    """Extract and parse JSON data from a ChimeraX info command response.

    ChimeraX 1.11.1 returns json_values[0] as a JSON-encoded string.
    This handles both string and already-parsed formats for robustness.

    Returns a list of dicts (one per model/chain/attribute row).
    """
    import json as _json

    json_values = result.get("json_values", [])
    if not json_values:
        return []

    raw = json_values[0]
    if raw is None:
        return []

    # Bad output must not be reported as an empty session.
    if isinstance(raw, str):
        try:
            raw = _json.loads(raw)
        except _json.JSONDecodeError as exc:
            raise ValueError("Invalid JSON in ChimeraX info response") from exc

    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list) and all(isinstance(row, dict) for row in raw):
        return raw
    raise ValueError("Expected a list of objects in ChimeraX info response")


# ---------------------------------------------------------------------------
# 14. cleanup
# ---------------------------------------------------------------------------

async def cleanup() -> None:
    """Close the shared aiohttp session."""
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
        _session = None
