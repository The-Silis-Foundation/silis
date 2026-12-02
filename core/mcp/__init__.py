"""
silis/core/mcp/__init__.py
Model Context Protocol (MCP) Streamable HTTP server, async EDA job manager,
and live Qt6 GUI synchronization bridge for Silis.
"""

from .protocol import SilisMCPServer, start_mcp_server, run_stdio_bridge
from .jobs import MCPJobManager, decode_eda_error
from .registry import SilisMCPContext

__all__ = [
    "SilisMCPServer",
    "SilisMCPContext",
    "MCPJobManager",
    "start_mcp_server",
    "run_stdio_bridge",
    "decode_eda_error",
]
