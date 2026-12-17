"""Pure-stdlib MCP (Model Context Protocol) JSON-RPC 2.0 server over stdio."""

from .server import MCPServer, SessionBridge, run_stdio

__all__ = ["MCPServer", "SessionBridge", "run_stdio"]
