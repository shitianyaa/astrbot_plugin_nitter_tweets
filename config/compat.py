"""Backward-compatible imports for the public config API."""

try:
    from . import *  # noqa: F403
    from . import __all__ as __all__
except ImportError:
    from config import *  # noqa: F403
    from config import __all__ as __all__
