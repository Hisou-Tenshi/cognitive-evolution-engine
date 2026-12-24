"""Deterministic topic selection, coverage statistics and scoring.

ISOLATION INVARIANT: this package MUST NEVER import DomainProfile, FeedbackRecord or
TeachingSpec, and never reads user feedback. Difficulty belongs solely to ZPD/TeachingSpec.
"""
