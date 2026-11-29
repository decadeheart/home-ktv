"""Small single-household access boundary for a self-hosted lyrics screen."""
import secrets
import time
from collections import OrderedDict, deque
from urllib.parse import urlsplit


class CloudAuth:
    cookie_name = "__Secure-ktv_session"

    def __init__(self, viewer_token, publisher_token, public_origin, base_path="/ktv"):
        def valid_token(token):
            return (isinstance(token, str) and len(token) >= 24 and token.isascii()
                    and not any(char.isspace() for char in token))
        if not valid_token(publisher_token):
            raise ValueError("云端需要至少 24 字符的采集端密钥")
        if viewer_token is not None and (not valid_token(viewer_token) or viewer_token == publisher_token):
            raise ValueError("网页访问密钥需至少 24 字符且不同于采集端密钥")
        origin = urlsplit(public_origin)
        if origin.scheme != "https" or not origin.hostname or origin.username or origin.password or origin.path not in ("", "/") or origin.query or origin.fragment:
            raise ValueError("public-origin 必须是无路径的 HTTPS 域名")
        self.viewer_token = viewer_token
        self.requires_viewer = viewer_token is not None
        self.publisher_token = publisher_token
        self.origin = public_origin.rstrip("/")
        self.host = origin.netloc
        self.base_path = base_path
        self.sessions = OrderedDict()
        self.attempts = OrderedDict()
        self.socket_sessions = {}

    def publisher(self, request):
        supplied = request.headers.get("Authorization", "")
        return supplied.isascii() and secrets.compare_digest(supplied, "Bearer " + self.publisher_token)

    def valid_session(self, token):
        deadline = self.sessions.get(token, 0)
        if deadline <= time.monotonic():
            self.sessions.pop(token, None)
            return False
        return True

    def authenticated(self, request):
        return not self.requires_viewer or self.valid_session(request.cookies.get(self.cookie_name, ""))

    def login(self, token, address):
        if not self.requires_viewer:
            return None, 200
        current = time.monotonic()
        recent = self.attempts.setdefault(address, deque())
        while recent and current - recent[0] >= 60:
            recent.popleft()
        if len(recent) >= 10:
            return None, 429
        recent.append(current)
        while len(self.attempts) > 1024:
            self.attempts.popitem(last=False)
        if not isinstance(token, str) or not token.isascii() or not secrets.compare_digest(token, self.viewer_token):
            return None, 401
        self.attempts.pop(address, None)
        cookie = secrets.token_urlsafe(32)
        self.sessions[cookie] = current + 30 * 24 * 3600
        while len(self.sessions) > 128:
            self.sessions.popitem(last=False)
        return cookie, 200

    def logout(self, token):
        self.sessions.pop(token, None)

    def set_cookie(self, response, cookie):
        response.set_cookie(self.cookie_name, cookie, max_age=30 * 24 * 3600,
                            path=(self.base_path or "") + "/", secure=True, httponly=True, samesite="Strict")

    def clear_cookie(self, response):
        response.del_cookie(self.cookie_name, path=(self.base_path or "") + "/", secure=True, httponly=True, samesite="Strict")
