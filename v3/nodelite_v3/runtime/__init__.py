"""Pluggable CoW Sandbox Backends for NodeLite V3 (Rev. 3.1)."""

from .base import SandboxBackend, SandboxHandle
from .overlay_priv import PrivilegedOverlayBackend
from .overlay_bwrap import RootlessBwrapBackend
from .thin_docker import ThinDockerBackend

__all__ = [
    "SandboxBackend",
    "SandboxHandle",
    "PrivilegedOverlayBackend",
    "RootlessBwrapBackend",
    "ThinDockerBackend",
]
