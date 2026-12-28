"""Random firings against the real code, for as long as you like: `mise run soak -- --help`.

Two phases, each with its own seeds:

core    the firing core and the recorder with the simulated kiln, a tick a second (`core.py`)
klippy  the whole module in Klipper's host code, killed at bad moments (`klippy.py`)

One seed is one scenario, and always the same one. `shared.py` has what both must never do.
"""
