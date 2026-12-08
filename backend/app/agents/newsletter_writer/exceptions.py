"""Exceptions for the newsletter writer agent."""

from __future__ import annotations


class WriterError(Exception):
    """Base class for newsletter generation failures."""


class NoContentError(WriterError):
    """Raised when there are no verified articles to write from."""


class UnknownSectionError(WriterError):
    """Raised when a regeneration target section is not recognized."""


class DraftLockedError(WriterError):
    """Raised when editing a draft that is already approved / published."""


class DraftNotFoundError(WriterError):
    """Raised when a newsletter has no draft to work on."""
