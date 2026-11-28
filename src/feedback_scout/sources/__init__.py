"""Registry of available feedback sources."""

from __future__ import annotations

from .base import Source
from .discourse import Discourse
from .enterprise import EnterpriseVoices
from .github import GitHubIssues
from .hackernews import HackerNews
from .imports import Imports
from .reddit import Reddit
from .reviewsites import ReviewSites
from .stackexchange import StackExchange
from .web import WebSearch

REGISTRY: dict[str, type[Source]] = {
    cls.name: cls
    for cls in (HackerNews, Reddit, StackExchange, GitHubIssues, Discourse, WebSearch, ReviewSites, EnterpriseVoices, Imports)
}

DEFAULT_SOURCES = [name for name, cls in REGISTRY.items() if cls.default_enabled]

__all__ = ["REGISTRY", "DEFAULT_SOURCES", "Source"]
