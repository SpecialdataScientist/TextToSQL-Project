class RequestError(RuntimeError):
    """An application-authored message safe to return to the API caller."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code
