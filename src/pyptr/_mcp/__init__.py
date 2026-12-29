"""MCP: tools of other programs as Python functions."""

# Not lazy: importing the submodule later would put it in the place of the function `namespace`.
from .client import close_all
from .config import mcp_add, mcp_remove
from .namespace import catalog, direct_tools, mcp, namespace

__all__ = ["catalog", "close_all", "direct_tools", "mcp", "mcp_add", "mcp_remove", "namespace"]
