"""omp: a small Python SDK for the Open Memory Protocol.

Every public name is resolved on first use, so importing `omp` stays cheap and
one module never drags in the others.
"""

from importlib import import_module

__version__ = "0.1.0"

_NAMES = {
    "Memory": "memory",
    "load": "memory",
    "loads": "memory",
    "check": "memory",
    "Store": "store",
    "MemoryStore": "store",
    "Receipt": "store",
    "ReceiptLine": "store",
    "CursorExpired": "store",
    "MemoryNotFound": "store",
    "FolderStore": "folder",
    "open": "folder",
    "connect": "remote",
    "RemoteStore": "remote",
    "RemoteError": "remote",
    "SyncResult": "remote",
    "sync": "remote",
    "serve": "server",
    "Server": "server",
    "serve_mcp": "mcp",
}
_MODULES = ("memory", "frontmatter", "store", "folder", "remote", "server", "oauth", "mcp")

__all__ = sorted([*_NAMES, "oauth"])


def __getattr__(name):
    if name in _NAMES:
        return getattr(import_module("." + _NAMES[name], __name__), name)
    if name in _MODULES:
        return import_module("." + name, __name__)
    raise AttributeError(f"module 'omp' has no attribute {name!r}")


def __dir__():
    # so that dir(omp) and tab completion show the lazily loaded names
    return sorted({*globals(), *_NAMES, *_MODULES})
