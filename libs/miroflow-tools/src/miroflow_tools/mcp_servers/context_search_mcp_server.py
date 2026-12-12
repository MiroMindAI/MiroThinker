# Copyright (c) 2025 MiroMind
# This source code is licensed under the Apache 2.0 License.

import asyncio
import json
import os
from typing import Annotated
from urllib.parse import urlsplit

import aiohttp
from fastmcp import FastMCP
from pydantic import Field

mcp = FastMCP("context-search-mcp-server")


@mcp.tool()
async def context_search(
    query: Annotated[str, Field(min_length=1, max_length=500)],
    num_results: Annotated[int, Field(ge=1, le=100, strict=True)] = 5,
) -> str:
    """Search the web with Context.dev and return source URLs and relevant excerpts.

    Args:
        query: Search query, up to 500 characters.
        num_results: Maximum number of results, from 1 to 100 (default: 5).

    Returns:
        JSON containing results with title, url and content. Content contains
        query-relevant Highlights, or the search description when unavailable;
        it is not full page content. Errors and partial responses return [ERROR].
    """
    if not query.strip():
        return "[ERROR]: Context search requires a non-empty query."
    api_key = os.environ.get("CONTEXT_DEV_API_KEY")
    if not api_key:
        return "[ERROR]: CONTEXT_DEV_API_KEY is not set."

    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=60, connect=10),
            auto_decompress=False,
        ) as session:
            async with session.post(
                "https://api.context.dev/v1/web/search",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Accept-Encoding": "identity",
                },
                json={
                    "query": query,
                    "numResults": max(10, num_results),
                    "highlightsOptions": {"enabled": True},
                },
                allow_redirects=False,
            ) as response:
                if response.status in (401, 403):
                    return "[ERROR]: Context authentication failed. Check CONTEXT_DEV_API_KEY."
                if response.status == 402:
                    return "[ERROR]: Context credits are exhausted. Check your account balance."
                if response.status == 429:
                    return "[ERROR]: Context rate limit reached. Try again later."
                if response.status != 200:
                    return f"[ERROR]: Context search failed (HTTP {response.status})."
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    if len(body) + len(chunk) > 2_000_000:
                        return (
                            "[ERROR]: Context search response exceeded 2,000,000 bytes."
                        )
                    body.extend(chunk)
        data = json.loads(body)
    except asyncio.TimeoutError:
        return "[ERROR]: Context search timed out. Try again later."
    except aiohttp.ClientError:
        return "[ERROR]: Unable to connect to Context search."
    except (ValueError, RecursionError):
        return "[ERROR]: Context returned an invalid search response."

    if (
        not isinstance(data, dict)
        or "error" in data
        or "error_code" in data
        or not isinstance(data.get("results"), list)
    ):
        return "[ERROR]: Context returned an invalid search response."
    if "partial" in data and data["partial"] is not False:
        return (
            "[ERROR]: Context search returned an incomplete response. Try again later."
        )

    results = []
    for item in data["results"][:num_results]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("url"), str)
            or not isinstance(item.get("title", ""), str)
            or not isinstance(item.get("description", ""), str)
        ):
            return "[ERROR]: Context returned an invalid search result."
        try:
            parsed_url = urlsplit(item["url"])
            port = parsed_url.port
        except ValueError:
            return "[ERROR]: Context returned an invalid source URL."
        if (
            parsed_url.scheme not in ("http", "https")
            or not parsed_url.hostname
            or parsed_url.username is not None
            or parsed_url.password is not None
            or (port is not None and not 1 <= port <= 65535)
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in item["url"])
        ):
            return "[ERROR]: Context returned an invalid source URL."
        content = item.get("description", "")
        highlights = item.get("highlights")
        if isinstance(highlights, dict) and highlights.get("code") == "SUCCESS":
            passages = highlights.get("highlights")
            if isinstance(passages, list) and all(
                isinstance(passage, str) for passage in passages
            ):
                content = "\n".join(p.strip() for p in passages if p.strip()) or content
        results.append(
            {"title": item.get("title", ""), "url": item["url"], "content": content}
        )
    return json.dumps({"query": query, "results": results}, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run(transport="stdio")
