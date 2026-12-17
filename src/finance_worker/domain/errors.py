class RemoteError(Exception):
    def __init__(
        self,
        service: str,
        operation: str,
        status: int | None = None,
        *,
        retry_after: int = 0,
        ambiguous: bool = False,
    ):
        self.service = service
        self.status = status
        self.retry_after = retry_after
        self.ambiguous = ambiguous
        super().__init__(
            f"{service} {operation} failed ({status or 'transport or response error'})"
        )
