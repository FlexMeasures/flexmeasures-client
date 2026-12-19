class ContentTypeError(Exception):
    """Raised when the response from the API is not in the expected format"""

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class WrongHostError(Exception):
    """Raised when the host includes the scheme (http:// or https://)"""

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class EmptyPasswordError(Exception):
    """Raised when the password is empty"""

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class EmailValidationError(Exception):
    """Raised when the email is not in the correct format"""

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class WrongAPIVersionError(Exception):
    """Raised when the API version is not in the versions list"""

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class InsufficientServerVersionError(Exception):
    """Raised when the Server version is too low for a given feature"""

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class JobFailedError(Exception):
    """Raised when a background job ends in a non-successful terminal state"""

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class JobTimeoutError(Exception):
    """Raised when a background job does not reach a terminal state in time"""

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class RefreshTokenCallbackError(Exception):
    """Raised when the refresh_token_callback fails to take a new refresh token.

    The client keeps the new tokens in memory and goes on working with them,
    but where the server has just rotated the refresh token, the one stored before is no longer valid.
    The callback's own exception is chained as the cause.
    """

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class RequestOutcomeUnknownError(ConnectionError):
    """Raised when a request that is not to be retried timed out, so that it is unknown whether the server handled it."""

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class ConcurrentUpdateError(Exception):
    """Raised when attributes could not be written because another client kept changing them in between.

    The server answered each attempt with 412 (Precondition Failed),
    as the attributes changed after they were read.
    """

    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class StaleETagError(ConcurrentUpdateError):
    """Raised when the server refused a write with 412 (Precondition Failed), as the ``ETag`` sent in ``If-Match`` no longer matches.

    Another client changed what was written to after the caller read it (with that ``ETag``),
    so the server kept that change and wrote nothing.
    Read the values again, with their new ``ETag``, redo the change and write again,
    or let a ``modify_..._attribute_namespace`` helper of the client do that.
    """
