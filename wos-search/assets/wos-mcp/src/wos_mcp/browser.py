import asyncio
import json
import re
from contextlib import AsyncExitStack
from importlib.resources import files
from urllib.parse import urlsplit

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from .config import Settings
from .errors import WosError

HOSTS = {"www.webofscience.com", "webofscience.com", "webofscience.clarivate.cn"}


def wos_url(url: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname in HOSTS
        and parsed.port in (None, 443)
        and not parsed.username
        and not parsed.password
    )


def tool_text(result) -> str:
    text = "\n".join(c.text for c in result.content if c.type == "text")
    if result.isError:
        raise WosError(
            "chrome_tool_error", "Chrome DevTools call failed. Check Chrome and debugging."
        )
    return text


def parse_evaluation(text: str) -> dict:
    match = re.search(r"```json\s*([\s\S]*?)\s*```", text)
    try:
        value = json.loads(match.group(1) if match else text)
    except (ValueError, TypeError) as exc:
        raise WosError(
            "chrome_protocol_error", "Unexpected Chrome evaluation response format."
        ) from exc
    if not isinstance(value, dict):
        raise WosError("chrome_protocol_error", "Expected a structured browser response.")
    return value


class ChromeBridge:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.session: ClientSession | None = None
        self.stack: AsyncExitStack | None = None
        self.lock = asyncio.Lock()
        self.worker: asyncio.Task | None = None
        self.queue: asyncio.Queue = asyncio.Queue()

    async def connect(self) -> None:
        if self.session is not None:
            return
        stack = AsyncExitStack()
        try:
            read, write = await stack.enter_async_context(stdio_client(self.settings.downstream()))
            session = await stack.enter_async_context(ClientSession(read, write))
            await asyncio.wait_for(session.initialize(), self.settings.timeout_seconds)
            self.session, self.stack = session, stack
        except BaseException:
            await stack.aclose()
            raise

    async def close(self) -> None:
        if self.worker:
            await self.queue.put(None)
            await self.worker
            self.worker = None

    async def _run(self) -> None:
        # stdio_client uses an AnyIO task group. Enter and exit it in this SAME task,
        # even though upstream MCP tool calls arrive in different request tasks.
        try:
            while (job := await self.queue.get()) is not None:
                name, args, future = job
                if future.cancelled():
                    continue
                try:
                    await self.connect()
                    result = await asyncio.wait_for(
                        self.session.call_tool(name, args),
                        self.settings.timeout_seconds,
                    )
                    value = tool_text(result)
                except WosError as exc:
                    if not future.done():
                        future.set_exception(exc)
                except TimeoutError:
                    if not future.done():
                        future.set_exception(WosError("chrome_timeout", "Chrome timed out."))
                except Exception:
                    if not future.done():
                        future.set_exception(
                            WosError(
                                "chrome_unavailable",
                                "Cannot connect to Chrome DevTools MCP.",
                            )
                        )
                    if self.stack:
                        await self.stack.aclose()
                    self.session = self.stack = None
                else:
                    if not future.done():
                        future.set_result(value)
        finally:
            if self.stack:
                await self.stack.aclose()
            self.session = self.stack = None

    async def call(self, name: str, args: dict) -> str:
        if self.worker is None:
            self.worker = asyncio.create_task(self._run())
        future = asyncio.get_running_loop().create_future()
        await self.queue.put((name, args, future))
        return await future

    async def page(self) -> int:
        text = await self.call("list_pages", {})
        pages = []
        for line in text.splitlines():
            match = re.match(r"^(\d+): .*\((https://[^\s]+)\)(.*)$", line)
            if match and wos_url(match.group(2)):
                pages.append((int(match.group(1)), "[selected]" in match.group(3)))
        if self.settings.page_id is not None:
            if self.settings.page_id not in [p[0] for p in pages]:
                raise WosError(
                    "wos_tab_missing", "Configured page ID is not an open WoS HTTPS tab."
                )
            return self.settings.page_id
        if not pages:
            raise WosError(
                "wos_tab_missing", "Open WoS in Chrome and complete a manual search first."
            )
        return next((p[0] for p in pages if p[1]), pages[-1][0])

    async def evaluate(self, script: str, page_id: int) -> dict:
        text = await self.call("evaluate_script", {"function": script, "pageId": page_id})
        return parse_evaluation(text)

    async def status(self) -> dict:
        async with self.lock:
            page = await self.page()
            script = files("wos_mcp").joinpath("scripts/session.js").read_text(encoding="utf-8")
            return {**await self.evaluate(script, page), "page_id": page}

    async def request(
        self, endpoint: str, body: dict, expected_page: int | None = None
    ) -> tuple[int, dict]:
        async with self.lock:
            page = await self.page() if expected_page is None else expected_page
            script = files("wos_mcp").joinpath("scripts/request.js").read_text(encoding="utf-8")
            payload = {
                "endpoint": endpoint,
                "body": body,
                "timeoutMs": int(self.settings.request_timeout_seconds * 1000),
            }
            script = script.replace("__WOS_INPUT__", json.dumps(payload, ensure_ascii=True))
            return page, await self.evaluate(script, page)
