"""Compatibility shim for the `FastMCP` import location.

`FastMCP` lives under `mcp.server.fastmcp` since FastMCP merged into the
SDK. Re-export it here so the rest of the codebase has a single import site.
"""

__all__ = ["FastMCP"]

from mcp.server.fastmcp import FastMCP
