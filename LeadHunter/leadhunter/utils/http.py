"""Shared download error; incomplete batches do not replace stored data."""


class DownloadError(Exception):
    """The download did not complete successfully."""
