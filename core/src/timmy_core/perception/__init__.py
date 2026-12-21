"""Perception: Timmy's eyes (the `vision` role, LFM3-VL-2B) for screenshots and images."""
from .vision import VisionError, build_messages, look, parse_point, parse_point_detailed, point_prompt

__all__ = ["VisionError", "build_messages", "look", "parse_point", "parse_point_detailed", "point_prompt"]
