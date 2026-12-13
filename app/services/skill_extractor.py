"""Backward-compatible skill extraction.

The matcher owns the curated vocabulary and aliases. Older pipeline modules
import ``extract_skills`` from here, so delegate to that single implementation
instead of maintaining a second list or guessing skills from arbitrary words.
"""

try:
    from app.services.matcher import SKILLS as SKILLS_DB, extract_skills
except ImportError:  # direct module import in small scripts
    from matcher import SKILLS as SKILLS_DB, extract_skills  # type: ignore

__all__ = ["SKILLS_DB", "extract_skills"]
