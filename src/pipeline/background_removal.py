"""rembg-based background removal (pipeline fix — Ideogram `V_2` does not
reliably honor transparent-background prompt instructions; every candidate
is stripped here, before it can reach QC Judge, so nothing with a baked-in
solid background ever ships. See `src/clients/ideogram.py`'s module
docstring for the background context this replaces reliance on prompt text
for.

Caller contract: this function mutates the file at `image_path` in place and
raises on any failure (corrupt image, model load/inference error) — it does
not catch anything itself. `src/pipeline/orchestrator.py` is the fail-closed
boundary: it wraps this call per-candidate, logs to `logs/errors/`, and
drops the candidate rather than letting an exception here crash the run.
"""

from pathlib import Path
from typing import Optional

from rembg import new_session, remove
from rembg.sessions.base import BaseSession

# `rembg.remove()` builds a fresh onnxruntime.InferenceSession (~6s, verified
# locally) every call unless one is passed in — with 4+ candidates per lane
# that adds up fast. Cached lazily at module scope so it's built once per
# process and every subsequent call only pays inference time (~0.1s).
_session: Optional[BaseSession] = None


def _get_session() -> BaseSession:
    global _session
    if _session is None:
        _session = new_session("u2net")
    return _session


def strip_background(image_path: Path) -> None:
    """In-place background removal. Result is guaranteed transparent PNG."""
    original_bytes = image_path.read_bytes()
    stripped_bytes = remove(original_bytes, session=_get_session())
    image_path.write_bytes(stripped_bytes)
