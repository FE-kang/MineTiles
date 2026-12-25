"""Domain exceptions for MineTiles."""


class MineTilesError(RuntimeError):
    """Base error for expected operational failures."""


class ConfigError(MineTilesError):
    """Invalid or missing configuration."""


class CatalogError(MineTilesError):
    """Invalid flight catalog or source imagery state."""


class ValidationError(MineTilesError):
    """A tileset, region, or other input failed validation."""


class PublishError(MineTilesError):
    """A release could not be published or activated."""


class LockTimeoutError(MineTilesError):
    """Another MineTiles process holds the state lock."""


class CommandError(MineTilesError):
    """An external command failed to start or returned non-zero."""

    def __init__(self, message: str, *, returncode: int | None = None, log_path=None):
        super().__init__(message)
        self.returncode = returncode
        self.log_path = log_path
