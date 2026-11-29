import asyncio
import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from aiohttp import web

from ktv_sync.google_login import GoogleLogin, GoogleLoginError, _google_verify


CLIENT_ID = "123456789-test.apps.googleusercontent.com"
CREDENTIAL = "signedheader.signedpayload.signedsignature"


class GoogleLoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = 1800000000
        self.claims = {}
        self.verifier = Mock(side_effect=lambda credential, client_id: dict(self.claims))
        self.auth = self.create()
        self.others = []

    def create(self, **kwargs):
        options = {"client_id": CLIENT_ID, "clock": lambda: self.now, "verifier": self.verifier}
        options.update(kwargs)
        return GoogleLogin(Path(self.temp.name), **options)

    async def asyncTearDown(self):
        await self.auth.close()
        for other in self.others:
            await other.close()
        self.temp.cleanup()

    def request(self, cookies=None, remote="127.0.0.1"):
        return SimpleNamespace(cookies=cookies or {}, remote=remote)

    def prepare(self, changes=None, cookies=None, auth=None):
        auth = auth or self.auth
        challenge, cookie = auth.begin(self.request(cookies))
        self.claims = {"aud": CLIENT_ID, "iss": "https://accounts.google.com", "sub": "google-sub-123",
                       "iat": self.now, "exp": self.now + 3600, "email_verified": True,
                       "email": "singer@example.net", "name": "歌友", "nonce": challenge["nonce"]}
        self.claims.update(changes or {})
        request = self.request(dict(cookies or {}, **{auth.challenge_cookie_name: cookie}))
        return request, challenge

    async def signin(self, changes=None, cookies=None, auth=None):
        auth = auth or self.auth
        request, challenge = self.prepare(changes, cookies, auth)
        token, user = await auth.login(request, CREDENTIAL, challenge["csrfToken"])
        return token, user

    async def test_unconfigured_is_fail_closed(self):
        auth = self.create(client_id=None)
        self.others.append(auth)
        self.assertFalse(auth.configured)
        self.assertIsNone(auth.user(self.request()))
        with self.assertRaises(GoogleLoginError) as raised:
            auth.begin(self.request())
        self.assertEqual(raised.exception.code, "google_unconfigured")
        with self.assertRaises(GoogleLoginError):
            await auth.login(self.request(), CREDENTIAL, "csrf")
        self.verifier.assert_not_called()

    async def test_challenge_cookie_binding_and_independent_csrf(self):
        request, challenge = self.prepare()
        self.assertEqual(challenge["clientId"], CLIENT_ID)
        cookie = request.cookies[self.auth.challenge_cookie_name]
        self.assertEqual(len({cookie, challenge["nonce"], challenge["csrfToken"]}), 3)
        for bad_request, bad_csrf in ((self.request(), challenge["csrfToken"]),
                                      (request, "wrong"), (request, "非法校验")):
            with self.assertRaises(GoogleLoginError) as raised:
                await self.auth.login(bad_request, CREDENTIAL, bad_csrf)
            self.assertEqual(raised.exception.status, 403)
        self.verifier.assert_not_called()
        token, user = await self.auth.login(request, CREDENTIAL, challenge["csrfToken"])
        self.assertTrue(token)
        self.assertEqual(user["email"], "singer@example.net")
        self.verifier.assert_called_once_with(CREDENTIAL, CLIENT_ID)
        with self.assertRaises(GoogleLoginError) as raised:
            await self.auth.login(request, CREDENTIAL, challenge["csrfToken"])
        self.assertEqual(raised.exception.code, "invalid_login_challenge")

    async def test_failure_consumes_challenge_before_verification_and_sanitizes_error(self):
        request, challenge = self.prepare()
        self.verifier.side_effect = ValueError("private-token: " + CREDENTIAL)
        with self.assertRaises(GoogleLoginError) as raised:
            await self.auth.login(request, CREDENTIAL, challenge["csrfToken"])
        self.assertNotIn(CREDENTIAL, str(raised.exception))
        self.assertEqual(raised.exception.code, "invalid_google_token")
        with self.assertRaises(GoogleLoginError) as raised:
            await self.auth.login(request, CREDENTIAL, challenge["csrfToken"])
        self.assertEqual(raised.exception.code, "invalid_login_challenge")
        self.verifier.assert_called_once()

    async def test_expired_challenge_and_new_challenge_replacement(self):
        request, challenge = self.prepare()
        self.now += self.auth.challenge_seconds
        with self.assertRaises(GoogleLoginError):
            await self.auth.login(request, CREDENTIAL, challenge["csrfToken"])
        request, challenge = self.prepare()
        self.auth.begin(request)
        with self.assertRaises(GoogleLoginError):
            await self.auth.login(request, CREDENTIAL, challenge["csrfToken"])
        self.verifier.assert_not_called()

    async def test_claim_validation_rejects_wrong_identity_replay_and_bad_timestamps(self):
        changes = [{"aud": "another-client"}, {"aud": [CLIENT_ID]}, {"iss": "https://attacker.example"},
                   {"iat": self.now + 61}, {"iat": self.now - 61}, {"iat": True},
                   {"iat": float("nan")}, {"exp": self.now}, {"exp": float("inf")},
                   {"exp": "tomorrow"}, {"email_verified": "true"}, {"email_verified": False},
                   {"sub": ""}, {"sub": "private\nvalue"}, {"sub": "x" * 256},
                   {"email": "not-an-email"}, {"email": "a@b\n"}, {"nonce": "other-browser"},
                   {"nonce": None}, {"azp": "another-client"}, {"exp": 10 ** 1000}]
        for change in changes:
            with self.subTest(change=change):
                request, challenge = self.prepare(change)
                with self.assertRaises(GoogleLoginError) as raised:
                    await self.auth.login(request, CREDENTIAL, challenge["csrfToken"])
                self.assertEqual(raised.exception.code, "invalid_google_token")
        self.assertEqual(self.auth._db.execute("SELECT COUNT(*) FROM google_sessions").fetchone()[0], 0)

    async def test_signature_is_verified_by_injected_verifier_not_decoded_locally(self):
        request, challenge = self.prepare()
        self.verifier.return_value = None
        self.verifier.side_effect = RuntimeError("network URL with " + CREDENTIAL)
        with self.assertRaises(GoogleLoginError) as raised:
            await self.auth.login(request, CREDENTIAL, challenge["csrfToken"])
        self.assertEqual(raised.exception.code, "google_unavailable")
        self.assertNotIn(CREDENTIAL, str(raised.exception))
        self.assertEqual(self.auth._db.execute("SELECT COUNT(*) FROM google_users").fetchone()[0], 0)

    async def test_malformed_credential_is_rejected_without_worker(self):
        for credential in (None, 123, "just-a-token", "a" * 13000, "header.payload.签名"):
            request, challenge = self.prepare()
            with self.assertRaises(GoogleLoginError) as raised:
                await self.auth.login(request, credential, challenge["csrfToken"])
            self.assertEqual(raised.exception.code, "invalid_google_token")
        self.verifier.assert_not_called()

    async def test_sessions_persist_with_stable_sub_identity_not_email_identity(self):
        cookie, user = await self.signin()
        await self.auth.close()
        restored = self.create()
        self.others.append(restored)
        request = self.request({restored.cookie_name: cookie})
        self.assertEqual(restored.user(request), user)
        _, renamed = await self.signin({"email": "new-email@example.org", "name": "新昵称"}, auth=restored)
        self.assertEqual(renamed["id"], user["id"])
        _, different = await self.signin({"sub": "google-sub-other", "email": "new-email@example.org"}, auth=restored)
        self.assertNotEqual(different["id"], user["id"])
        self.assertNotEqual(user["id"], "google-sub-123")

    async def test_only_session_hash_is_persisted_and_database_is_private(self):
        cookie, _ = await self.signin()
        data = self.auth.database_path.read_bytes()
        self.assertNotIn(cookie.encode(), data)
        self.assertNotIn(CREDENTIAL.encode(), data)
        self.assertIn(hashlib.sha256(cookie.encode()).hexdigest().encode(), data)
        self.assertEqual(stat.S_IMODE(self.auth.database_path.stat().st_mode), 0o600)
        self.assertEqual(self.auth._db.execute("PRAGMA journal_mode").fetchone()[0], "delete")

    async def test_session_expiry_audience_change_and_cookie_rotation(self):
        first, user = await self.signin()
        second, _ = await self.signin(cookies={self.auth.cookie_name: first})
        self.assertIsNone(self.auth.user(self.request({self.auth.cookie_name: first})))
        self.assertIsNotNone(self.auth.user(self.request({self.auth.cookie_name: second})))
        different_app = self.create(client_id="987654321-other.apps.googleusercontent.com")
        self.others.append(different_app)
        self.assertIsNone(different_app.user(self.request({different_app.cookie_name: second})))
        self.now += self.auth.session_seconds
        self.assertIsNone(self.auth.user(self.request({self.auth.cookie_name: second})))

    async def test_logout_requires_matching_session_csrf_and_revokes_persisted_session(self):
        cookie, user = await self.signin()
        request = self.request({self.auth.cookie_name: cookie})
        for invalid in (None, "wrong", "非 ASCII"):
            with self.assertRaises(GoogleLoginError) as raised:
                self.auth.logout(request, invalid)
            self.assertEqual(raised.exception.code, "csrf_invalid")
        self.auth.logout(request, user["csrfToken"])
        self.assertIsNone(self.auth.user(request))
        with self.assertRaises(GoogleLoginError) as raised:
            self.auth.validate_csrf(request, user["csrfToken"])
        self.assertEqual(raised.exception.code, "login_required")

    async def test_secure_scoped_http_only_cookies_and_clear(self):
        response = web.Response()
        self.auth.set_challenge_cookie(response, "challenge")
        challenge = response.cookies[self.auth.challenge_cookie_name]
        self.assertEqual(challenge["max-age"], str(self.auth.challenge_seconds))
        self.auth.set_cookie(response, "session")
        cookie = response.cookies[self.auth.cookie_name]
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(cookie["path"], "/ktv/")
        self.assertEqual(cookie["max-age"], str(7 * 24 * 3600))
        self.assertEqual(response.cookies[self.auth.challenge_cookie_name]["max-age"], "0")
        self.auth.clear_cookie(response)
        self.assertEqual(response.cookies[self.auth.cookie_name]["max-age"], "0")
        local = self.create(secure=False, base_path="")
        self.others.append(local)
        local.set_cookie(response, "local-session")
        self.assertFalse(response.cookies[local.cookie_name]["secure"])
        self.assertEqual(response.cookies[local.cookie_name]["path"], "/")
        self.assertFalse(local.cookie_name.startswith("__Secure-"))

    async def test_profile_controls_are_removed_without_requiring_gmail(self):
        _, user = await self.signin({"iss": "accounts.google.com", "name": " 歌友\u202e\x00  A ", "email": "singer@custom.example"})
        self.assertEqual(user["name"], "歌友 A")
        self.assertEqual(user["email"], "singer@custom.example")
        _, user = await self.signin({"name": None})
        self.assertEqual(user["name"], "Google 用户")

    async def test_pending_and_rate_limits_are_bounded_and_expire(self):
        auth = self.create(pending_limit=1, rate_limit=2)
        self.others.append(auth)
        auth.begin(self.request())
        with self.assertRaises(GoogleLoginError) as raised:
            auth.begin(self.request())
        self.assertEqual(raised.exception.code, "login_busy")
        with self.assertRaises(GoogleLoginError) as raised:
            auth.begin(self.request())
        self.assertEqual(raised.exception.code, "login_rate_limited")
        self.now += auth.challenge_seconds
        auth.begin(self.request())
        self.assertEqual(len(auth._pending), 1)
        for index in range(1100):
            try:
                auth.begin(self.request(remote="peer-%d" % index))
            except GoogleLoginError:
                pass
        self.assertLessEqual(len(auth._attempts), 1024)

    async def test_session_capacity_prunes_oldest_and_user_capacity_fails_closed(self):
        auth = self.create(session_limit=3, per_user_limit=2, user_limit=2)
        self.others.append(auth)
        first, _ = await self.signin(auth=auth)
        self.now += 1
        second, _ = await self.signin(auth=auth)
        self.now += 1
        third, _ = await self.signin(auth=auth)
        self.assertIsNone(auth.user(self.request({auth.cookie_name: first})))
        self.assertIsNotNone(auth.user(self.request({auth.cookie_name: second})))
        self.now += 1
        await self.signin({"sub": "another-user"}, auth=auth)
        self.now += 1
        await self.signin({"sub": "another-user"}, auth=auth)
        self.assertIsNone(auth.user(self.request({auth.cookie_name: second})))
        self.assertIsNotNone(auth.user(self.request({auth.cookie_name: third})))
        self.assertEqual(auth._db.execute("SELECT COUNT(*) FROM google_sessions").fetchone()[0], 3)
        with self.assertRaises(GoogleLoginError) as raised:
            await self.signin({"sub": "too-many-users"}, auth=auth)
        self.assertEqual(raised.exception.code, "login_capacity")

    async def test_timeout_does_not_release_worker_slot_or_allow_backlog(self):
        release = threading.Event()
        entered = threading.Event()

        def blocked(credential, client_id):
            entered.set()
            release.wait(3)
            raise ValueError("private failure after timeout")

        auth = self.create(verifier=blocked, max_workers=1, verification_timeout=0.02)
        self.others.append(auth)
        try:
            request, challenge = self.prepare(auth=auth)
            with self.assertRaises(GoogleLoginError) as raised:
                await auth.login(request, CREDENTIAL, challenge["csrfToken"])
            self.assertEqual(raised.exception.code, "google_unavailable")
            self.assertTrue(entered.is_set())
            request, challenge = self.prepare(auth=auth)
            with self.assertRaises(GoogleLoginError) as raised:
                await auth.login(request, CREDENTIAL, challenge["csrfToken"])
            self.assertEqual(raised.exception.code, "login_busy")
            self.assertEqual(len(auth._inflight), 1)
        finally:
            release.set()
            await asyncio.gather(*(asyncio.wrap_future(future) for future in auth._inflight), return_exceptions=True)
        auth._verify = self.verifier
        cookie, _ = await self.signin(auth=auth)
        self.assertIsNotNone(auth.user(self.request({auth.cookie_name: cookie})))

    async def test_cancelled_http_request_does_not_allow_duplicate_verification(self):
        entered, release = threading.Event(), threading.Event()

        def blocked(credential, client_id):
            entered.set()
            release.wait(3)
            return {}

        auth = self.create(verifier=blocked, max_workers=1)
        self.others.append(auth)
        request, challenge = self.prepare(auth=auth)
        task = asyncio.create_task(auth.login(request, CREDENTIAL, challenge["csrfToken"]))
        try:
            for _ in range(100):
                if entered.is_set():
                    break
                await asyncio.sleep(0.001)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(len(auth._inflight), 1)
            with self.assertRaises(GoogleLoginError) as raised:
                await auth.login(request, CREDENTIAL, challenge["csrfToken"])
            self.assertEqual(raised.exception.code, "invalid_login_challenge")
        finally:
            release.set()
            await asyncio.gather(*(asyncio.wrap_future(future) for future in auth._inflight), return_exceptions=True)

    async def test_storage_failure_is_sanitized(self):
        request, challenge = self.prepare()
        self.auth._db.execute("PRAGMA query_only=ON")
        with self.assertRaises(GoogleLoginError) as raised:
            await self.auth.login(request, CREDENTIAL, challenge["csrfToken"])
        self.assertEqual(raised.exception.code, "login_storage_unavailable")
        self.assertNotIn("sqlite", str(raised.exception))

    async def test_client_id_rejects_secrets_and_malformed_configuration(self):
        for invalid in ("", "not-a-client-id", "GOCSPX-private-secret", "123-no-suffix",
                        "abc-test.apps.googleusercontent.com", "123-test.apps.googleusercontent.com\n"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.create(client_id=invalid)


class GoogleProductionVerificationTests(unittest.TestCase):
    """Exercise Google's real signature/audience verifier with an offline key."""

    @classmethod
    def setUpClass(cls):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from google.auth.crypt import RSASigner

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        cls.signer = RSASigner.from_string(pem, key_id="offline-test-key")
        public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                              serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        cls.cert_response = SimpleNamespace(status=200, data=json.dumps({"offline-test-key": public}).encode())

    def signed(self, **changes):
        from google.auth import jwt
        now = int(time.time())
        claims = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "123456789",
                  "iat": now, "exp": now + 600, "email_verified": True,
                  "email": "singer@example.org", "nonce": "offline-challenge"}
        claims.update(changes)
        return jwt.encode(self.signer, claims).decode()

    def test_real_library_accepts_signature_with_bounded_certificate_transport(self):
        with patch("google.auth.transport.requests.Request.__call__", return_value=self.cert_response) as transport:
            claims = _google_verify(self.signed(), CLIENT_ID)
        self.assertEqual(claims["sub"], "123456789")
        self.assertEqual(transport.call_args.kwargs["timeout"], (2, 3))
        self.assertEqual(transport.call_args.args[0], "https://www.googleapis.com/oauth2/v1/certs")
        self.assertEqual(transport.call_count, 1)

    def test_unsigned_tampered_wrong_audience_expired_and_future_tokens_are_rejected(self):
        def encode(value):
            return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

        original = self.signed()
        header, payload, signature = original.split(".")
        changed_claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        changed_claims["email"] = "attacker@example.org"
        tampered = ".".join((header, encode(changed_claims), signature))
        unsigned = ".".join((encode({"alg": "none", "kid": "offline-test-key"}), payload, ""))
        wrong_audience = self.signed(aud="987-other.apps.googleusercontent.com")
        expired = self.signed(iat=int(time.time()) - 600, exp=int(time.time()) - 120)
        future = self.signed(iat=int(time.time()) + 120)
        with patch("google.auth.transport.requests.Request.__call__", return_value=self.cert_response):
            for label, token in (("unsigned", unsigned), ("tampered", tampered),
                                 ("wrong audience", wrong_audience), ("expired", expired), ("future", future)):
                with self.subTest(label=label), self.assertRaises(ValueError):
                    _google_verify(token, CLIENT_ID)


if __name__ == "__main__":
    unittest.main()
