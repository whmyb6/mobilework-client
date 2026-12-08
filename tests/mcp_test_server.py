"""测试用 MCP stdio server（mcp 2.x MCPServer）：提供 echo 与 add 两个工具。"""
import sys
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("test-server")


@mcp.tool()
def echo(text: str) -> str:
    """回显输入文本。"""
    return f"ECHO: {text}"


@mcp.tool()
def add(a: float, b: float) -> float:
    """两数相加。"""
    return a + b


if __name__ == "__main__":
    mcp.run(transport="stdio")
