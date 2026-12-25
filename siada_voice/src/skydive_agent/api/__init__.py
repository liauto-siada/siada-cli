"""HTTP + Full-Duplex WebSocket API for skydive-agent."""
from .server import create_app

__all__ = ["create_app"]
