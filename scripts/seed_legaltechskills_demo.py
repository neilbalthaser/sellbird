"""Thin CLI wrapper around ``sellbird.demo_seed`` for direct script invocation."""

from __future__ import annotations

from sellbird.demo_seed import seed, seed_home_demo
from sellbird.paths import PROJECT_ROOT

__all__ = ["seed", "seed_home_demo"]


if __name__ == "__main__":
    seed_home_demo(PROJECT_ROOT)
