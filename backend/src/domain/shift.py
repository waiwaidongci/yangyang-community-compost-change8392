"""Compatibility facade for whole-shift segmented handover.

The canonical implementation lives in :mod:`src.domain.shift_handoff`; this
module re-exports its public surface so callers using a shorter resource name
keep working.
"""
from src.domain.shift_handoff import *  # noqa: F401,F403
from src.domain.shift_handoff import (  # noqa: F401
    SIGNATURE_POLICY,
    ShiftRuleError,
    analyze_junction_windows,
    coerce_segments,
    derive_shift_binding,
    merge_segments,
    normalize_parameters,
    normalize_rows,
    normalize_segment_envelope,
    normalize_signature_payload,
    replay_shift,
    signature_state,
    window_span,
)
