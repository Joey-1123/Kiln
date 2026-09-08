"""Fish trainer stack.

Full per-task trainer closure for post-training: config schema, task
wrappers, monitoring callbacks, and the support utilities they depend on.

The package is intentionally lazy: no trainer module imports ``torch`` or
``trl`` at module top, so this package can be imported in Kiln's
lightweight (CPU-only) startup path.
"""

__version__ = "0.1.0"
