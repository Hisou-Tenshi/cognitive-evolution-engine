"""Pure vector similarity helpers (NumPy) used for verification and features."""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        raise ValueError(f"Vector length mismatch: {len(a)} vs {len(b)}")
    va = np.asarray(a, dtype=np.float64)
    vb = np.asarray(b, dtype=np.float64)
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


def clamp_cosine_feature(score: float) -> float:
    """Clamp a cosine score from [-1, 1] into a non-negative similarity feature [0, 1]."""
    if math.isnan(score):
        return 0.0
    return max(0.0, min(1.0, score))
