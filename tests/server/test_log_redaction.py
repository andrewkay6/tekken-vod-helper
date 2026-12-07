"""Access-log credential redaction: the bootstrap token and the OAuth callback pair.

Packet 03's :class:`~tekken_vod_helper.server.__main__.BootstrapCredentialFilter` blanks
the bootstrap credential out of uvicorn's access log; packet 20's ledger recorded contract
gap 3 as the same exposure on ``/api/v1/integrations/youtube/callback``, where Google
redirects the browser with the single-use ``state`` and the one-time authorization
``code`` in the address. This file holds that contract:

* the bootstrap path keeps redacting ``token`` exactly as packet 03 froze it, and
  :data:`BOOTSTRAP_TOKEN_MASK` keeps its ``token=[redacted]`` text;
* the callback path redacts ``code`` and ``state`` in either order, leaves every
  non-sensitive parameter (and their order) exactly as it arrived, and never touches
  another path's query string - a ``token``, ``code`` or ``state`` on any other route
  is not this filter's business;
* a record of any other shape is passed through untouched rather than guessed at, and
  :func:`install_access_log_filter` stays idempotent;
* the end-to-end check replays uvicorn's own access-log call and reads the formatted
  line, so the claim is about what the operator's console shows, not about the regex.

No socket is opened and no uvicorn server is started: the filter rewrites a
``logging.LogRecord``, so every check here drives the logger the same way uvicorn's
access log does - ``logger.info('%s - "%s %s HTTP/%s" %d', client, method, path,
version, status)``.
"""

import logging

import pytest

from tekken_vod_helper.server.__main__ import (
    BOOTSTRAP_TOKEN_MASK,
    BootstrapCredentialFilter,
    install_access_log_filter,
)

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
CALLBACK_PATH = "/api/v1/integrations/youtube/callback"

#: uvicorn's own access-log format string, the one its default configuration installs.
UVICORN_ACCESS_FORMAT = '%s - "%s %s HTTP/%s" %d'

#: Distinctive canaries: a leaked value would be unmistakable in a formatted line.
BOOTSTRAP_TOKEN = "bootstrap-credential-canary"
AUTH_CODE = "4%2F0AoTH0-one-time-authorization-code"
AUTH_STATE = "single-use-state-abc123"


def access_record(path: str) -> logging.LogRecord:
    """A record shaped exactly like uvicorn's per-request access-log call."""
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=UVICORN_ACCESS_FORMAT,
        args=("127.0.0.1:52340", "GET", path, "1.1", 200),
        exc_info=None,
    )
    return record


@pytest.fixture
def access_logger():
    """uvicorn's access logger, stripped and restored around each check.

    The real logger may carry filters and handlers from earlier checks in the session
    (``test_boot.py`` runs the server ``main`` in-process, and this file installs the
    filter too), so each test gets a clean slate and hands the original back.
    """
    logger = logging.getLogger("uvicorn.access")
    saved = (
        logger.filters[:],
        logger.handlers[:],
        logger.level,
        logger.propagate,
    )
    logger.filters[:] = []
    logger.handlers[:] = []
    logger.propagate = False
    logger.setLevel(logging.INFO)
    yield logger
    logger.filters[:], logger.handlers[:] = saved[0], saved[1]
    logger.level, logger.propagate = saved[2], saved[3]


class _CollectHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def install_collecting(access_logger: logging.Logger) -> _CollectHandler:
    """Attach the filter under test and a handler that keeps the formatted lines."""
    install_access_log_filter()
    handler = _CollectHandler()
    access_logger.addHandler(handler)
    return handler


def log(access_logger: logging.Logger, path: str) -> str:
    access_logger.info(UVICORN_ACCESS_FORMAT, "127.0.0.1:52340", "GET", path, "1.1", 200)
    return access_logger.handlers[-1].lines[-1]  # type: ignore[attr-defined]


# --------------------------------------------------------------- the bootstrap half


def test_the_bootstrap_token_still_is_blanked_wherever_it_sits(access_logger):
    """Packet 03's contract is unchanged: the credential never reaches the log line."""
    handler = install_collecting(access_logger)

    log(access_logger, f"{BOOTSTRAP_PATH}?token={BOOTSTRAP_TOKEN}")
    log(access_logger, f"{BOOTSTRAP_PATH}?x=1&token={BOOTSTRAP_TOKEN}&y=2")
    log(access_logger, BOOTSTRAP_PATH)

    assert handler.lines[0] == (
        '127.0.0.1:52340 - "GET /api/v1/session/bootstrap?token=[redacted] HTTP/1.1" 200'
    )
    assert BOOTSTRAP_TOKEN not in handler.lines[0]
    assert "x=1" in handler.lines[1] and "y=2" in handler.lines[1]
    assert BOOTSTRAP_TOKEN not in handler.lines[1], handler.lines[1]
    assert handler.lines[2] == '127.0.0.1:52340 - "GET /api/v1/session/bootstrap HTTP/1.1" 200'
    assert BOOTSTRAP_TOKEN_MASK == "token=[redacted]", "the marker text is the contract"


# ---------------------------------------------------------------- the callback half


def test_the_callback_blanks_the_code_and_state_in_the_order_google_sent(access_logger):
    """Gap 3's fix: both values die, the order and the non-sensitive parameters live."""
    handler = install_collecting(access_logger)

    log(access_logger, f"{CALLBACK_PATH}?code={AUTH_CODE}&state={AUTH_STATE}&scope=yt-upload")
    log(access_logger, f"{CALLBACK_PATH}?state={AUTH_STATE}&scope=yt-upload&code={AUTH_CODE}")

    assert handler.lines[0] == (
        '127.0.0.1:52340 - "GET /api/v1/integrations/youtube/callback'
        "?code=[redacted]&state=[redacted]&scope=yt-upload HTTP/1.1\" 200"
    )
    assert handler.lines[1] == (
        '127.0.0.1:52340 - "GET /api/v1/integrations/youtube/callback'
        "?state=[redacted]&scope=yt-upload&code=[redacted] HTTP/1.1\" 200"
    )
    for line in handler.lines:
        assert AUTH_CODE not in line, line
        assert AUTH_STATE not in line, line
        assert "scope=yt-upload" in line, line


def test_the_callback_blanks_url_encoded_values_without_touching_the_rest(access_logger):
    """Google's code and state are percent-encoded; the run between separators dies whole."""
    handler = install_collecting(access_logger)

    log(
        access_logger,
        f"{CALLBACK_PATH}?code=4%2F0AoTH0%3Fx%3D1&state=abc%2123&prompt=consent",
    )

    line = handler.lines[0]
    assert "4%2F0AoTH0" not in line, line
    assert "abc%2123" not in line, line
    assert "code=[redacted]&state=[redacted]&prompt=consent" in line, line


def test_the_callback_blanks_one_present_value_and_leaves_an_absent_one_alone(access_logger):
    """The refusal answers Google sends carry ``error`` but no ``code``; only state hides."""
    handler = install_collecting(access_logger)

    log(access_logger, f"{CALLBACK_PATH}?state={AUTH_STATE}&error=access_denied")
    log(access_logger, f"{CALLBACK_PATH}?error=access_denied")

    assert "state=[redacted]" in handler.lines[0]
    assert AUTH_STATE not in handler.lines[0], handler.lines[0]
    assert "error=access_denied" in handler.lines[0], handler.lines[0]
    assert handler.lines[1] == (
        '127.0.0.1:52340 - "GET /api/v1/integrations/youtube/callback'
        '?error=access_denied HTTP/1.1" 200'
    )


# ------------------------------------------------------- every other path stays put


def test_a_query_string_on_another_path_is_logged_exactly_as_it_arrived(access_logger):
    """Only the two frozen paths are rewritten; a lookalike parameter is not a secret."""
    handler = install_collecting(access_logger)

    paths = [
        "/api/v1/jobs?cursor=5",
        "/editor?code=1",
        "/api/v1/health?token=keep-me",
        f"/api/v1/integrations/youtube/authorize?code={AUTH_CODE}",
        f"/api/v1/integrations/youtube/callback/extra?code={AUTH_CODE}&state={AUTH_STATE}",
    ]
    for path in paths:
        log(access_logger, path)

    assert handler.lines[0] == '127.0.0.1:52340 - "GET /api/v1/jobs?cursor=5 HTTP/1.1" 200'
    assert handler.lines[1] == '127.0.0.1:52340 - "GET /editor?code=1 HTTP/1.1" 200'
    assert "token=keep-me" in handler.lines[2]
    # A different route - even one of the same family - keeps its own query intact.
    assert AUTH_CODE in handler.lines[3], handler.lines[3]
    assert AUTH_CODE in handler.lines[4] and AUTH_STATE in handler.lines[4], handler.lines[4]


def test_a_record_of_any_other_shape_is_passed_through_untouched(access_logger):
    """Another emitter, a pre-formatted message, a short tuple: none is guessed at."""
    install_access_log_filter()
    shapes = [
        None,
        "a fully formatted message with no args",
        ("only", "two"),
        ("127.0.0.1:1", "GET", 42, "1.1", 200),
        {},
    ]
    for args in shapes:
        record = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="should-not-change",
            args=args,
            exc_info=None,
        )
        # Logger.filter returns the record itself when every filter accepts it.
        assert access_logger.filter(record) is record, "a filtered record is still logged"
        assert record.args == args, (args, record.args)


# ---------------------------------------------------------------- the installer


def test_install_access_log_filter_stacks_nothing(access_logger):
    """One filter per process, however many times the installer runs."""
    install_access_log_filter()
    install_access_log_filter()
    install_access_log_filter()
    assert (
        sum(isinstance(f, BootstrapCredentialFilter) for f in access_logger.filters) == 1
    ), access_logger.filters
    assert isinstance(BootstrapCredentialFilter(), logging.Filter)


# -------------------------------------------------- the line the operator would read


def test_the_formatted_access_line_shows_no_raw_code_or_state(access_logger):
    """The end-to-end claim: uvicorn's own call, its own format, the masked line.

    This replays what the running server does per request - ``uvicorn.access`` at INFO
    with the default format - so the assertion is about the operator's console rather
    than about the regex that feeds it.
    """
    handler = install_collecting(access_logger)

    log(
        access_logger,
        f"{CALLBACK_PATH}?code={AUTH_CODE}&state={AUTH_STATE}",
    )

    assert len(handler.lines) == 1
    line = handler.lines[0]
    assert line == (
        '127.0.0.1:52340 - "GET /api/v1/integrations/youtube/callback'
        '?code=[redacted]&state=[redacted] HTTP/1.1" 200'
    )
    assert "[redacted]" in line
    assert AUTH_CODE not in line, line
    assert AUTH_STATE not in line, line
    # The raw value's percent-encoding is not a fragment that survives either: a code
    # that was url-encoded is still one secret, and the line must not hint at its shape.
    assert "4%2F0" not in line, line