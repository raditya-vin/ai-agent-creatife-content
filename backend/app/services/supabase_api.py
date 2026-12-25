"""Small synchronous Supabase Auth/PostgREST client for request scoped CRUD."""
import json
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class SupabaseAPIError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


class SupabaseAPI:
    def __init__(self, url: str, api_key: str, timeout: int = 15):
        self.base = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def request(self, path: str, user_token: str, method: str = "GET", body=None,
                prefer: str | None = None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {
            "apikey": self.api_key,
            "Authorization": f"Bearer {user_token}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        if prefer:
            headers["Prefer"] = prefer
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=self.timeout) as response:
                payload = response.read()
                return json.loads(payload) if payload else None
        except HTTPError as exc:
            # Keep only Supabase's structured error fields; never expose request
            # headers, credentials, or arbitrary response data.
            try:
                payload = json.loads(exc.read(4096).decode("utf-8", errors="replace"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = {}
            if isinstance(payload, dict):
                code = str(payload.get("code", ""))[:64]
                message = str(payload.get("message", "Supabase request was rejected"))[:512]
                if code:
                    message = f"{code}: {message}"
            else:
                message = "Supabase request was rejected"
            raise SupabaseAPIError(exc.code, message) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise SupabaseAPIError(502, "Could not reach Supabase") from exc
        except json.JSONDecodeError as exc:
            raise SupabaseAPIError(502, "Supabase returned an invalid response") from exc

    def verify_user(self, token: str) -> dict:
        return self.request("/auth/v1/user", token)

    def select_project(self, project_id: str, token: str):
        path = "/rest/v1/projects?select=id,name,description,created_at,updated_at&id=eq." + quote(project_id)
        rows = self.request(path, token)
        return rows[0] if rows else None

