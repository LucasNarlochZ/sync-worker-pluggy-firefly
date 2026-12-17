import httpx
import structlog

logger = structlog.get_logger()


class Discord:
    def __init__(self, http: httpx.Client, url: str):
        self.http = http
        self.url = url

    def send(self, message: str) -> bool:
        if not self.url:
            return True
        try:
            response = self.http.post(
                self.url,
                params={"wait": "true"},
                follow_redirects=False,
                json={"content": message, "allowed_mentions": {"parse": []}},
            )
            if response.is_success:
                return True
            logger.warning(
                "notification",
                operation="discord",
                outcome="http_error",
                status_code=response.status_code,
            )
        except httpx.HTTPError:
            logger.warning("notification", operation="discord", outcome="transport_error")
        return False
