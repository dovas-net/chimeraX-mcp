"""Exercise the installed MCP server and HTTP transport without a ChimeraX GUI."""

import asyncio
import base64
import json
import sys
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from chimerax_mcp.core_server import CORE_TOOL_NAMES


@pytest.mark.parametrize("profile", ["full", "core"])
async def test_session_over_stdio_and_http(profile, tmp_path):
    requests = []
    previews = []
    jpeg = b"\xff\xd8\xff" + b"preview" + b"\xff\xd9"

    async def command_page(request):
        requests.append(request.path)
        return web.Response(text="<title>Chimera Web Command Line</title>")

    async def run(request):
        assert not request.query_string
        assert request.content_type == "multipart/form-data"
        command = (await request.post())["command"]
        requests.append(command)
        response = {"json values": [], "python values": [], "log messages": {}, "error": None}
        if command.startswith("save "):
            # The argument is quoted and can contain spaces or escaped backslashes.
            filename, end = json.JSONDecoder().raw_decode(command[5:])
            assert command[5 + end:] == " width 640 height 480 supersample 1 quality 90"
            path = Path(filename)
            path.write_bytes(jpeg)
            previews.append(path)
        elif command == "turn y 30":
            return web.Response(text="Rotated the view")  # REST without JSON mode
        elif command == "version":
            response["log messages"]["info"] = ["ChimeraX test server"]
        else:
            response["error"] = {"type": "UserError", "message": "Unknown command"}
        return web.json_response(response)

    app = web.Application()
    app.router.add_get("/cmdline.html", command_page)
    app.router.add_post("/run", run)

    async with TestServer(app) as http, asyncio.timeout(30):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "chimerax_mcp", "serve", "--profile", profile],
            env={"CHIMERAX_PORT": str(http.port), "TMPDIR": str(tmp_path)},
        )
        with (tmp_path / "server.log").open("w+") as log:
            async with stdio_client(params, errlog=log) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    tools = {t.name for t in (await client.list_tools()).tools}
                    if profile == "core":
                        assert tools == set(CORE_TOOL_NAMES)
                    else:
                        assert tools > set(CORE_TOOL_NAMES)
                    assert "preview_image" in tools

                    version = await client.call_tool("run_command", {"command": "version"})
                    assert not version.isError
                    assert "ChimeraX test server" in version.content[0].text

                    result = await client.call_tool("preview_image", {"width": 640, "height": 480})
                    assert not result.isError
                    image, = result.content
                    assert image.type == "image" and image.mimeType == "image/jpeg"
                    assert base64.b64decode(image.data) == jpeg
                    assert len(previews) == 1 and not previews[0].parent.exists()

                    error = await client.call_tool("run_command", {"command": "turn y 30"})
                    assert error.isError
                    assert "json true" in error.content[0].text
            log.seek(0)
            assert "Unclosed client session" not in log.read()

    assert requests.count("/cmdline.html") == 1
    assert requests.count("turn y 30") == 1
