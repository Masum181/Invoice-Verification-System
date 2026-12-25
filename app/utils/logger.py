"""Configure application logging to the console and the project logger directory."""

import logging
from pathlib import Path

LOG_DIRECTORY = Path(__file__).resolve().parents[2] / "logger"
LOG_FILE = LOG_DIRECTORY / "app.log"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


def configure_logging() -> None:
    """Write application and Uvicorn log messages to logger/app.log."""
    LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(LOG_FORMAT)
    root_logger = logging.getLogger()

    file_handler = next(
        (
            handler
            for handler in root_logger.handlers
            if isinstance(handler, logging.FileHandler)
            and Path(handler.baseFilename) == LOG_FILE
        ),
        None,
    )
    if file_handler is None:
        file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
        file_handler.setFormatter(formatter)

    root_logger.setLevel(logging.INFO)
    if file_handler not in root_logger.handlers:
        root_logger.addHandler(file_handler)
    stream_handler = next(
        (
            handler
            for handler in root_logger.handlers
            if isinstance(handler, logging.StreamHandler)
            and not isinstance(handler, logging.FileHandler)
        ),
        None,
    )
    if stream_handler is None:
        stream_handler = logging.StreamHandler()
        root_logger.addHandler(stream_handler)
    stream_handler.setFormatter(formatter)

    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.setLevel(logging.INFO)
        if file_handler not in uvicorn_logger.handlers:
            uvicorn_logger.addHandler(file_handler)
        uvicorn_logger.propagate = False

__all__ = ["configure_logging", "logging"]
