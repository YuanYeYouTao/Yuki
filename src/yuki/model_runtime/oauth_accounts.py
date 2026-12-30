"""ChatGPT plan accounts: Yuki's own Sign in with ChatGPT registration and tokens.

The account file sits beside the model profiles but outside their configuration bundle:
a token refresh changes neither a Profile nor the bundle revision, so it never splits a
running Work's chain.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from contextvars import Context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
from cryptography.hazmat.primitives.hashes import SHA256

from yuki.execution_trace.phases import model_detail
from yuki.llm.base import LLMAuthenticationError, LLMUnavailableError
from yuki.model_runtime.models import CHATGPT_PLAN_BASE_URL
from yuki.model_runtime.secrets import read_private_file
from yuki.workspace.artifact_lock import ArtifactRootLock

logger = logging.getLogger(__name__)

ISSUER = "https://auth.openai.com"
# OpenAI accepts only the literal loopback address. Nothing listens here: the operator
# pastes the address the browser ended on, so sign-in works wherever the Bot runs.
REDIRECT_URI = "http://127.0.0.1:1455/auth/callback"
USAGE_URL = "https://chatgpt.com/settings/usage"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
REGISTRATION_CLIENT = "dynamic_agent_client"
AGENT_NAME = "Yuki"
LOGIN_SECONDS = 600
REFRESH_MARGIN_SECONDS = 300
# The saved refresh token can never succeed again; every other failure keeps it.
TERMINAL_REFRESH_ERRORS = frozenset(
    {
        "invalid_grant",
        "invalid_refresh_token",
        "token_expired",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "refresh_token_reused",
    }
)


class OAuthAccountError(Exception):
    """A sign-in step failed. The category is safe to show; no response text is kept."""

    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(category)


@dataclass(frozen=True, slots=True)
class OAuthAccountView:
    """What an operator may see of one account; never tokens or the issued client ID."""

    label: str
    status: str
    plan_scope: bool
    expires_at: float | None
    manage_usage_url: str = USAGE_URL


@dataclass(frozen=True, slots=True)
class _PendingLogin:
    state: str
    nonce: str
    verifier: str
    expires: float


@dataclass(slots=True)
class _Document:
    host_id: str
    accounts: dict[str, dict[str, Any]] = field(default_factory=dict)


def oauth_accounts_path(profile_path: Path) -> Path:
    return profile_path.with_name("model_oauth_accounts.json")


# Only registration and issuance metadata survive until the timer fires.
type _Grant = tuple[str, str, float]


def _grant(account: dict[str, Any]) -> _Grant:
    return account["client_id"], account["subject"], account["expires_at"]


class OAuthAccounts:
    """Own every read, refresh and write of the ChatGPT plan credentials."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._logins: dict[str, _PendingLogin] = {}
        self._lock = asyncio.Lock()
        # Model commands of the CLI run in a process of their own.
        self._file_lock = ArtifactRootLock(path.parent, f".{path.stem}.lock")
        self._running: set[asyncio.Task[Any]] = set()
        self._renewals: dict[str, tuple[_Grant, asyncio.TimerHandle]] | None = None

    async def start(self) -> None:
        """Only the application owner schedules renewals, never standalone clients."""
        self._renewals = {}

    async def close(self) -> None:
        pending, self._renewals = self._renewals, None
        if pending:
            for _, timer in pending.values():
                timer.cancel()
        if self._running:
            # Let every rotation already in progress reach its atomic write.
            done = asyncio.gather(*self._running, return_exceptions=True)
            try:
                await asyncio.shield(done)
            except asyncio.CancelledError:
                await done
                raise

    async def begin(self, label: str) -> str:
        """Start a sign-in and return the address the operator opens in a browser."""
        return await self._to_the_end(self._begin(label))

    async def complete(self, label: str, callback_url: str) -> OAuthAccountView:
        """Exchange the pasted callback once and save a verified, plan-enabled account."""
        login = self._logins.get(label)
        address = urlsplit(callback_url.strip())
        query = {key: values[0] for key, values in parse_qs(address.query).items()}
        if login is None or time.monotonic() > login.expires:
            raise OAuthAccountError("login_not_started")
        if (
            f"{address.scheme}://{address.netloc}{address.path}" != REDIRECT_URI
            or query.get("state") != login.state
        ):
            raise OAuthAccountError("callback_invalid")
        # One callback is spent once, whatever it carries.
        del self._logins[label]
        if "error" in query:
            raise OAuthAccountError(
                "access_denied" if query["error"] == "access_denied" else "callback_invalid"
            )
        return await self._to_the_end(self._exchange(label, login, query))

    async def access_token(
        self, label: str, *, rejected: str | None = None, model_request: bool = False
    ) -> str:
        """Return a usable token, refreshing at most once for all concurrent callers.

        ``rejected`` is a token OpenAI refused although it had not expired. Every failure
        here is raised before a model request exists, so the caller may use its fallback.
        """
        return await self._to_the_end(self._current_token(label, rejected, model_request))

    async def sign_out(self, label: str) -> bool:
        """Forget the tokens; return whether OpenAI confirmed the revocation."""
        return await self._to_the_end(self._revoke(label))

    async def views(self) -> tuple[OAuthAccountView, ...]:
        document = await asyncio.to_thread(self._read)
        accounts = document.accounts if document is not None else {}
        return tuple(self._view(label, account) for label, account in sorted(accounts.items()))

    async def _to_the_end[T](self, work: Coroutine[Any, Any, T]) -> T:
        """A cancelled caller must not lose a rotated token between receipt and save."""
        return await asyncio.shield(self._track(work))

    def _track[T](self, work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(work)
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return task

    @asynccontextmanager
    async def _exclusive(self) -> AsyncIterator[_Document | None]:
        """Read the latest file while no other caller or process may change it."""
        async with self._lock:
            descriptor = await asyncio.to_thread(self._file_lock.acquire, exclusive=True)
            try:
                yield await asyncio.to_thread(self._read)
            finally:
                self._file_lock.release(descriptor)

    async def _begin(self, label: str) -> str:
        async with self._exclusive() as document:
            if document is None:
                document = _Document(uuid.uuid4().urn)
                await asyncio.to_thread(self._write, document)
        account = document.accounts.get(label, {})
        login = _PendingLogin(
            state=secrets.token_urlsafe(48),
            nonce=secrets.token_urlsafe(48),
            verifier=secrets.token_urlsafe(48),
            expires=time.monotonic() + LOGIN_SECONDS,
        )
        self._logins[label] = login
        challenge = hashlib.sha256(login.verifier.encode()).digest()
        parameters = {
            "client_id": account.get("client_id", REGISTRATION_CLIENT),
            "ext_agent_host_id": document.host_id,
            "response_type": "code",
            "redirect_uri": REDIRECT_URI,
            "resource": CHATGPT_PLAN_BASE_URL,
            "scope": SCOPES,
            "state": login.state,
            "nonce": login.nonce,
            "code_challenge": base64.urlsafe_b64encode(challenge).decode().rstrip("="),
            "code_challenge_method": "S256",
        }
        if not account:
            parameters["agent_name_hint"] = AGENT_NAME
        return f"{ISSUER}/api/accounts/authorize?{urlencode(parameters)}"

    async def _exchange(
        self, label: str, login: _PendingLogin, query: dict[str, str]
    ) -> OAuthAccountView:
        async with self._exclusive() as document:
            if document is None:
                raise OAuthAccountError("login_not_started")
            saved = document.accounts.get(label, {})
            client_id = query.get("client_id") or saved.get("client_id")
            if (
                "code" not in query
                or not client_id
                or client_id == REGISTRATION_CLIENT
                or saved.get("client_id", client_id) != client_id
            ):
                raise OAuthAccountError("callback_invalid")
            async with httpx.AsyncClient(timeout=30) as client:
                try:
                    response = await self._token_request(
                        client,
                        grant_type="authorization_code",
                        client_id=client_id,
                        code=query["code"],
                        code_verifier=login.verifier,
                        redirect_uri=REDIRECT_URI,
                    )
                    if response.is_error:
                        raise OAuthAccountError("exchange_rejected")
                    granted = response.json()
                    subject = await self._subject(
                        client, granted.get("id_token"), client_id, login.nonce
                    )
                except (httpx.HTTPError, ValueError) as exc:
                    raise OAuthAccountError("unavailable") from exc
            if saved.get("subject", subject) != subject:
                raise OAuthAccountError("account_mismatch")
            self._unschedule(label)
            account = self._granted(granted, {"client_id": client_id, "subject": subject})
            document.accounts[label] = account
            await asyncio.to_thread(self._write, document)
        if account["status"] != "active":
            raise OAuthAccountError("plan_scope_missing")
        return self._view(label, account)

    def _unschedule(self, label: str) -> None:
        if self._renewals and (pending := self._renewals.pop(label, None)):
            pending[1].cancel()

    def _schedule(self, label: str, account: dict[str, Any]) -> None:
        if self._renewals is None:
            return
        grant = _grant(account)
        pending = self._renewals.get(label)
        if pending and pending[0] == grant:
            return
        self._unschedule(label)
        delay = account["expires_at"] - REFRESH_MARGIN_SECONDS - time.time()
        if delay > 0:
            # Do not pin the turn, model diagnostics or other request context.
            timer = asyncio.get_running_loop().call_later(
                delay, self._due, label, context=Context()
            )
            self._renewals[label] = grant, timer

    def _due(self, label: str) -> None:
        if self._renewals and (pending := self._renewals.get(label)):
            self._track(self._renew(label, pending[0]))

    async def _renew(self, label: str, expected: _Grant) -> None:
        try:
            async with self._exclusive() as document:
                # Another request or process can rotate or revoke while we wait.
                pending = self._renewals.get(label) if self._renewals else None
                if not pending or pending[0] != expected:
                    return
                self._unschedule(label)
                if document is None:
                    return
                account = document.accounts.get(label, {})
                if account.get("status") != "active" or _grant(account) != expected:
                    return
                remaining = account["expires_at"] - time.time()
                if remaining > REFRESH_MARGIN_SECONDS:
                    # The timer uses a monotonic clock, the grant uses wall time.
                    self._schedule(label, account)
                elif remaining > 0:
                    await self._refresh(document, label, account)
        except Exception as exc:  # noqa: BLE001
            # No consumer awaits this task. Report the category without the issuer's
            # payload or exception text. The next request rechecks the account.
            logger.warning("plan_renewal_failed category=%s", type(exc).__name__)

    async def _current_token(self, label: str, rejected: str | None, model_request: bool) -> str:
        async with self._exclusive() as document:
            account = document.accounts.get(label, {}) if document is not None else {}
            if document is None or account.get("status") != "active":
                raise LLMAuthenticationError(
                    "ChatGPT plan account needs sign-in",
                    diagnostics={"oauth": account.get("status", "signed_out")},
                )
            if (
                account["expires_at"] - REFRESH_MARGIN_SECONDS <= time.time()
                or account["access_token"] == rejected
            ):
                self._unschedule(label)
                with model_detail("authorization_refresh"):
                    account = await self._refresh(document, label, account)
            if model_request:
                self._schedule(label, account)
            token: str = account["access_token"]
            return token

    async def _refresh(
        self, document: _Document, label: str, account: dict[str, Any]
    ) -> dict[str, Any]:
        """Caller owns the cross-process lock through rotation and durable save."""
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await self._token_request(
                    client,
                    grant_type="refresh_token",
                    client_id=account["client_id"],
                    refresh_token=account["refresh_token"],
                )
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise LLMUnavailableError(
                "ChatGPT plan token refresh is unavailable", diagnostics={"oauth": "refresh"}
            ) from exc
        if response.is_success:
            account = self._granted(body, account)
        else:
            error = body.get("error") if isinstance(body, dict) else None
            code = error.get("code") if isinstance(error, dict) else error
            if code not in TERMINAL_REFRESH_ERRORS:
                raise LLMUnavailableError(
                    "ChatGPT plan token refresh was refused",
                    diagnostics={"oauth": "refresh", "http_status": response.status_code},
                )
            account = self._without_tokens(account, "needs_login")
        document.accounts[label] = account
        await asyncio.to_thread(self._write, document)
        if account["status"] != "active":
            raise LLMAuthenticationError(
                "ChatGPT plan account needs sign-in", diagnostics={"oauth": account["status"]}
            )
        return account

    async def _revoke(self, label: str) -> bool:
        async with self._exclusive() as document:
            if document is None or label not in document.accounts:
                raise OAuthAccountError("unknown_account")
            self._unschedule(label)
            account = document.accounts[label]
            confirmed = False
            if "refresh_token" in account:
                try:
                    async with httpx.AsyncClient(timeout=30) as client:
                        response = await client.post(
                            f"{ISSUER}/api/accounts/oauth/revoke",
                            data={
                                "client_id": account["client_id"],
                                "token": account["refresh_token"],
                                "token_type_hint": "refresh_token",
                            },
                        )
                    confirmed = response.is_success
                except httpx.HTTPError:
                    confirmed = False
            document.accounts[label] = self._without_tokens(account, "signed_out")
            await asyncio.to_thread(self._write, document)
            return confirmed

    @staticmethod
    def _view(label: str, account: dict[str, Any]) -> OAuthAccountView:
        return OAuthAccountView(
            label,
            account["status"],
            PLAN_SCOPE in account.get("scopes", ()),
            account.get("expires_at"),
        )

    @staticmethod
    async def _token_request(client: httpx.AsyncClient, **form: str) -> httpx.Response:
        return await client.post(
            f"{ISSUER}/api/accounts/oauth/token", data={**form, "resource": CHATGPT_PLAN_BASE_URL}
        )

    @staticmethod
    def _granted(body: dict[str, Any], account: dict[str, Any]) -> dict[str, Any]:
        """Replace the rotating values together; an absent scope keeps the last grant."""
        scopes = body["scope"].split() if "scope" in body else account.get("scopes", [])
        return {
            "client_id": account["client_id"],
            "subject": account["subject"],
            "access_token": body["access_token"],
            "refresh_token": body.get("refresh_token") or account["refresh_token"],
            "expires_at": time.time() + float(body["expires_in"]),
            "scopes": scopes,
            "status": "active" if PLAN_SCOPE in scopes else "plan_disabled",
        }

    @staticmethod
    def _without_tokens(account: dict[str, Any], status: str) -> dict[str, Any]:
        """Keep the registration, which the next sign-in must reuse."""
        return {
            "client_id": account["client_id"],
            "subject": account["subject"],
            "status": status,
        }

    @staticmethod
    async def _subject(client: httpx.AsyncClient, token: Any, client_id: str, nonce: str) -> str:
        """Verify the ID token as the OAuth contract requires and return its subject."""

        def decoded(part: str) -> bytes:
            return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

        try:
            head, payload, signature = token.split(".")
            header, claims = json.loads(decoded(head)), json.loads(decoded(payload))
            keys = (await client.get(f"{ISSUER}/.well-known/jwks.json")).raise_for_status().json()
            key = next(item for item in keys["keys"] if item.get("kid") == header["kid"])
            RSAPublicNumbers(
                int.from_bytes(decoded(key["e"])), int.from_bytes(decoded(key["n"]))
            ).public_key().verify(
                decoded(signature), f"{head}.{payload}".encode(), PKCS1v15(), SHA256()
            )
            audience = claims["aud"]
            valid = (
                header["alg"] == "RS256"
                and claims["iss"] == ISSUER
                and client_id in ([audience] if isinstance(audience, str) else audience)
                and claims["exp"] > time.time()
                and claims["nonce"] == nonce
            )
            subject = claims["sub"]
        except httpx.HTTPError:
            raise
        except (InvalidSignature, StopIteration, AttributeError, KeyError, TypeError, ValueError):
            raise OAuthAccountError("identity_invalid") from None
        if not valid or not isinstance(subject, str):
            raise OAuthAccountError("identity_invalid")
        return subject

    def _read(self) -> _Document | None:
        raw = read_private_file(self._path)
        if raw is None:
            return None
        try:
            value = json.loads(raw)
            if value["version"] != 1:
                raise ValueError("unsupported version")
            return _Document(value["host_id"], value["accounts"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("invalid model account file") from None

    def _write(self, document: _Document) -> None:
        content = json.dumps(
            {"version": 1, "host_id": document.host_id, "accounts": document.accounts}
        ).encode()
        # mkstemp creates the file readable by its owner only.
        descriptor, temporary = tempfile.mkstemp(prefix=".yuki-accounts-", dir=self._path.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._path)
        finally:
            Path(temporary).unlink(missing_ok=True)
