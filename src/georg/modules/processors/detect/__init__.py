# SPDX-License-Identifier: AGPL-3.0-only
"""Boundary detector: propose service and sermon boundaries from cached analysis."""

from georg.modules.processors.detect.llm import LlmBoundaryDetector, LlmDetectorOptions

__all__ = ["LlmBoundaryDetector", "LlmDetectorOptions"]
