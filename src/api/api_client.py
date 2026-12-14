import httpx
import asyncio
import time
import os
from dotenv import load_dotenv
import logging
from typing import Optional, Dict, Any
from asyncio import Lock
from telemetry import record_api_call, start_api_call, end_api_call, set_client_context
from common.auth import token_approval, token_id
import re
logger = logging.getLogger(__name__)


def _ehr_error_code(response: httpx.Response) -> str:
    """The EHR's ``code`` from an error body (e.g. RBAC_ERROR's number), or ``-``."""
    try:
        code = response.json().get("code")
    except Exception:
        return "-"
    return "-" if code is None else str(code)

# httpx logs every request URL at INFO, query string included, so a patient
# search by name or date of birth would write those values to the log. The
# per-request line below (method, endpoint without IDs, status, duration) is
# what we keep instead.
logging.getLogger("httpx").setLevel(logging.WARNING)

load_dotenv()


class CharmHealthAPIClient:
    _shared_token_cache: Dict[str, Dict[str, Any]] = {}
    _shared_token_locks: Dict[str, Lock] = {}

    def __init__(self, 
                 base_url: Optional[str] = None,
                 api_key: Optional[str] = None,
                 refresh_token: Optional[str] = None,
                 access_token: Optional[str] = None,
                 client_id: Optional[str] = None,
                 client_secret: Optional[str] = None,
                 redirect_uri: Optional[str] = None,
                 token_url: Optional[str] = None,
                 chis_session: Optional[str] = None,
                 account_id: Optional[str] = None,
                 session_cookie_name: Optional[str] = None,
                 max_retries: int = 3,
                 timeout: int = 30):
        self.base_url = base_url or os.getenv("CHARMHEALTH_BASE_URL")
        # A CHIS caller (common/auth.py): the access token is a CHIS Bearer for the
        # practice whose AppGroup id this is. It is sent as it came, never refreshed.
        self.account_id = account_id
        self.chis = bool(account_id) and not chis_session
        self.api_key = api_key or os.getenv("CHARMHEALTH_API_KEY")
        self.client_id = client_id or os.getenv("CHARMHEALTH_CLIENT_ID")
        self.client_secret = client_secret or os.getenv("CHARMHEALTH_CLIENT_SECRET")
        self.redirect_uri = redirect_uri or os.getenv("CHARMHEALTH_REDIRECT_URI")
        self.token_url = token_url or os.getenv("CHARMHEALTH_TOKEN_URL")

        # A caller that supplies an access token is acting for a specific user.
        # A bearer-auth client is the case with no refresh token at all — it keeps that
        # itself and re-mints. Falling back to CHARMHEALTH_REFRESH_TOKEN there
        # would pair a user's access token with the *server's* refresh token, so
        # the session would silently become the server's account on the first
        # refresh: a cross-tenant escalation that raises nothing and logs nothing.
        # A CHIS session (CH-1574) is a user credential of its own: the EHR
        # reads it from the Cookie header and applies that user's permissions.
        # It has nothing to refresh with, and the server's refresh token must
        # never stand in for it.
        self._chis_session = chis_session
        self._account_id = account_id
        self._session_cookie_name = session_cookie_name
        if chis_session and not (account_id and session_cookie_name):
            raise ValueError("A CHIS session needs an account_id and a session_cookie_name")
        self.user_scoped = bool(access_token or chis_session)
        if self.user_scoped:
            self.refresh_token = refresh_token
        else:
            self.refresh_token = refresh_token or os.getenv("CHARMHEALTH_REFRESH_TOKEN")

        # One of the two is required: a per-user access token, or a refresh token
        # to mint one with.
        if not self.refresh_token and not access_token and not chis_session:
            raise ValueError(
                "Missing credentials: supply an access_token (per-user) or a "
                "refresh_token (server-scoped)"
            )
        if self.chis:
            # A CHIS client sends only the caller's token. Without one it would send
            # "Bearer None", since the refresh token below is dropped.
            if not access_token:
                raise ValueError("A CHIS client (account_id) needs the caller's access_token")
            # Nothing Zoho applies: no client id, no refresh, no shared token cache.
            self.refresh_token = None
            self._token_jti = token_id(access_token)
            self._token_approval = token_approval(access_token)
        elif not self.client_id and not chis_session:
            # A CHIS session sends no Zoho credential, so it needs no client id.
            raise ValueError("Missing client_id")
        
        self.max_retries = max_retries
        self.timeout = timeout
        self._client: Optional[httpx.AsyncClient] = None
        self._token_lock = Lock()
        
        # Initialize with provided access token if available
        if access_token:
            self._auth_token = access_token
            # Set expiry to 1 hour from now (typical access token lifetime)
            # This allows the token to be used before attempting refresh
            self._token_expires_at = time.time() + 3600
            logger.info("API client initialized with provided access token (expires in ~1 hour)")
        else:
            self._auth_token = None
            self._token_expires_at = 0

    async def __aenter__(self):
        logger.info("Entering CharmHealth API client context")
        set_client_context(self.client_id)
        await self.ensure_client()
        return self
    
    async def __aexit__(self, exc_type, exc_value, traceback):
        logger.info("Exiting CharmHealth API client context")
        await self.close()
    
    async def ensure_client(self):
        logger.info("Ensuring CharmHealth API client")
        if self._client is None:
            headers = {
                "api_key": self.api_key,
                "Content-Type": "application/json",
                "Cache-Control": "no-cache"
            }
            if self._chis_session or self.chis:
                # api_key is the Zoho API's header; a CHIS caller has none to send.
                headers.pop("api_key")
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
                headers=headers,
            )
        
        
    async def close(self):
        if self._client:
            await self._client.aclose()
            self._client = None
    
    async def _get_auth_headers(self) -> Dict[str, str]:
        logger.info("Getting auth headers")
        if self._chis_session:
            # No Authorization and no api_key: the EHR checks a Bearer first, and
            # a session caller is proven to work with the cookie alone.
            return {
                "Cookie": f"{self._session_cookie_name}={self._chis_session}",
                "X-ACCOUNT-ID": self._account_id,
                "Content-Type": "application/json",
                "Cache-Control": "no-cache",
            }
        token = await self._get_valid_token()
        if self.chis:
            return {
                "Authorization": f"Bearer {token}",
                "X-ACCOUNT-ID": self.account_id,
                "Content-Type": "application/json",
                "Cache-Control": "no-cache"
            }
        return {
            "api_key": self.api_key,
            # "Authorization": f"Bearer {token}",
            "Authorization": f"Zoho-oauthtoken {token}",
            "Content-Type": "application/json",
            "Cache-Control": "no-cache"
        }
    
    async def _get_valid_token(self) -> str:
        logger.info("Getting valid CharmHealth API token")
        if self.chis:
            # The caller owns this token's lifetime; the EHR says when it has expired.
            return self._auth_token
        current_time = time.time()

        if self._auth_token and current_time < (self._token_expires_at - 300):
            return self._auth_token

        if not self.refresh_token:
            # A per-user session with nothing of its own to refresh with. Skip the
            # shared cache entirely: its key hashes the refresh token, so a
            # user-scoped client has no key of its own, and the entry it would
            # otherwise find belongs to whoever minted it. _refresh_token raises
            # a clear "re-authorise" error.
            return await self._refresh_token()

        key = self._token_cache_key()
        entry = self.__class__._shared_token_cache.get(key)
        if entry and current_time < (entry["expires_at"] - 300):
            self._auth_token = entry["token"]
            self._token_expires_at = entry["expires_at"]
            return entry["token"]

        lock = self.__class__._shared_token_locks.setdefault(key, Lock())
        async with lock:
            current_time = time.time()
            if self._auth_token and current_time < (self._token_expires_at - 300):
                return self._auth_token
            entry = self.__class__._shared_token_cache.get(key)
            if entry and current_time < (entry["expires_at"] - 300):
                self._auth_token = entry["token"]
                self._token_expires_at = entry["expires_at"]
                return entry["token"]
            return await self._refresh_token()
    

    async def _refresh_token(self) -> str:
        if not self.refresh_token:
            # A per-user session whose access token has expired. There is
            # nothing to refresh with, and borrowing the server's refresh token
            # would answer as the wrong account. Fail so the caller re-authorises.
            raise ValueError(
                "Access token expired and no per-user refresh token is available. "
                "The caller must supply a fresh token."
            )
        logger.info("Refreshing CharmHealth API token")
        logger.info(f"Token URL: {self.token_url}")
        logger.info(f"Client ID: {self.client_id}")
        logger.info(f"Client secret present: {bool(self.client_secret)}")
        logger.info(f"Refresh token present: {bool(self.refresh_token)}")
        
        headers = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json',
        }
        form = {
            'refresh_token': self.refresh_token,
            'client_id': self.client_id,
            'client_secret': self.client_secret,
            'redirect_uri': self.redirect_uri,
            'grant_type': 'refresh_token',
        }

        async with httpx.AsyncClient() as client:
            response = None
            try:
                response = await client.post(
                    self.token_url,
                    data=form,
                    headers=headers,
                    timeout=self.timeout
                )
                current_time = time.time()
                response.raise_for_status()
                token_data = response.json()
                new_token = token_data.get('access_token')
                expires_in = token_data.get('expires_in', 3600)
                if not new_token:
                    # Never the body: a reply without an access_token can still
                    # carry token material, and this message is logged and
                    # returned to the caller. The OAuth error code is enough.
                    raise ValueError(f"Failed to obtain new token (error: {token_data.get('error', 'unknown')})")

                self._auth_token = new_token
                self._token_expires_at = current_time + expires_in

                key = self._token_cache_key()
                self.__class__._shared_token_cache[key] = {
                    "token": new_token,
                    "expires_at": self._token_expires_at,
                }

                scopes = token_data.get('scope', '')
                scope_count = len(scopes.split()) if isinstance(scopes, str) else 0
                logger.info(f"Token refreshed successfully (expires_in={expires_in}s, scopes={scope_count})")
                return new_token

            except Exception as e:
                # `response` can still be None here — client.post() itself can raise
                # (connection refused, DNS failure, timeout) before it's ever assigned,
                # and referencing response.text unconditionally would replace that real
                # error with an UnboundLocalError, undermining the "a failed refresh
                # returns a clean error" goal this whole retry path exists for.
                # Status only — the OAuth server's reply body can carry token material.
                response_detail = f"status {response.status_code}" if response is not None else "no response received"
                logger.error(f"Failed to refresh token: {e} ({response_detail})")
                raise
    
    async def _make_request(self, method: str, endpoint: str, params: Optional[Dict[str, Any]] = None, data: Optional[Dict[str, Any]] = None, retry_count: int = 0, auth_retried: bool = False) -> Dict[str, Any]:
        logger.info(f"Making {method} request to {endpoint}")
        await self.ensure_client()
        start_time = time.time()

        # Remove any IDs from endpoint for metrics (an ID is an 18 digit number either between / and / or at the end)
        clean_endpoint = re.sub(r'/[0-9]{18}$', '', endpoint)
        clean_endpoint = re.sub(r'/[0-9]{18}/', '/', clean_endpoint)

        # Mark API call as starting
        start_api_call(self.client_id, clean_endpoint, method)

        api_success = False

        # Fetching headers is deliberately in its own try/except, separate from the
        # request try/except below. _get_auth_headers() -> _refresh_token() can raise
        # httpx.HTTPStatusError if the OAuth TOKEN endpoint itself returns a non-2xx
        # (e.g. a 401 for a bad/rotated client_secret) — if that were allowed to reach
        # the request try/except's `except httpx.HTTPStatusError as e:` clause below,
        # `e.response` would be the OAuth server's response, not the target API's, and
        # the status_code==401-triggers-a-refresh-and-retry logic there would wrongly
        # fire a second, unwanted refresh for a problem a second refresh cannot fix
        # (bad client_secret), plus mislabel the OAuth server's error as the target
        # endpoint's. Catching it here first, before that logic ever sees it, avoids both.
        try:
            headers = await self._get_auth_headers()
        except Exception as e:
            duration = time.time() - start_time
            record_api_call(self.client_id, False, clean_endpoint, method, duration)
            # start_api_call() above set the gauge active — this early return skips
            # the `finally` below (it belongs to the second try), so without this the
            # gauge for this (endpoint, method, client_id) sticks at "in flight"
            # forever. A dead refresh token sends every call down this path, so the
            # dashboard would read as permanently stuck mid-request during the exact
            # incident this code exists to handle.
            end_api_call(self.client_id, clean_endpoint, method, duration, False)
            logger.error(f"Token refresh failed while preparing request to {endpoint}: {e}")
            return {"error": f"Token refresh failed: {e}"}

        try:
            match method:
                case "GET":
                    response = await self._client.get(endpoint, params=params, headers=headers, timeout=self.timeout)
                case "POST":
                    response = await self._client.post(endpoint, json=data, params=params, headers=headers, timeout=self.timeout)
                case "POST_FORM":
                    # Some endpoints (e.g. billing statement send) bind their body as a named
                    # request parameter (<param type="JSONObject">), not a raw JSON body
                    # (<inputstream>) — those need application/x-www-form-urlencoded, not
                    # application/json, or the framework never resolves the parameter.
                    form_headers = {**headers, "Content-Type": "application/x-www-form-urlencoded"}
                    response = await self._client.post(endpoint, data=data, params=params, headers=form_headers, timeout=self.timeout)
                case "PUT":
                    response = await self._client.put(endpoint, json=data, params=params, headers=headers, timeout=self.timeout)
                case "DELETE":
                    response = await self._client.delete(endpoint, params=params, headers=headers, timeout=self.timeout)
                case _:
                    raise ValueError(f"Unsupported HTTP method: {method}")
                
            response.raise_for_status()
            result = response.json()
            duration = time.time() - start_time
            api_success = True
            logger.info(f"{method} {clean_endpoint} succeeded with status code {response.status_code} in {duration:.3f}s")
            # Record successful API call
            record_api_call(self.client_id, True, clean_endpoint, method, duration)
            return result
            
        except httpx.HTTPStatusError as e:
            # Record failed API call
            duration = time.time() - start_time
            record_api_call(self.client_id, False, clean_endpoint, method, duration)
            
            if e.response.status_code == 401 and self._chis_session:
                # The session expired or was signed out. There is nothing to
                # refresh; the user has to sign in again.
                logger.error(f"HTTP 401 on {method} {clean_endpoint}: the CHIS session was rejected")
                return {"error": "HTTP 401: the CHIS session was rejected; the user must sign in again"}
            if self.chis:
                # No refresh to retry with. Name the token and the EHR's own error code
                # (RBAC_ERROR for a role the service account lacks) so a failed run's
                # line points at the step that refused it. Never the token itself.
                logger.error(
                    f"HTTP error {e.response.status_code} on {method} {clean_endpoint} in {duration:.3f}s "
                    f"jti={self._token_jti} account={self.account_id} approval={self._token_approval} "
                    f"code={_ehr_error_code(e.response)}"
                )
                return {"error": f"HTTP {e.response.status_code}: {e.response.text}"}

            if e.response.status_code == 401 and not auth_retried:
                # Refresh and retry exactly once per request, regardless of max_retries.
                # A 401 that survives a *freshly refreshed* token means the token was
                # never the problem (e.g. the account's OAuth grant lacks the scope this
                # endpoint needs) — retrying up to max_retries times would just repeat
                # that same failure while repeatedly wiping the shared token cache
                # (_shared_token_cache is keyed by client_id+refresh_token, so it's shared
                # by every other in-flight call using the same credentials) for no benefit,
                # and risks compounding a real refresh-token problem if the one refresh
                # this does perform also fails.
                logger.warning("Received 401, forcing a single token refresh and retry")
                self._auth_token = None
                self._token_expires_at = 0
                try:
                    key = self._token_cache_key()
                    self.__class__._shared_token_cache.pop(key, None)
                except Exception:
                    pass
                return await self._make_request(method, endpoint, params, data, retry_count, auth_retried=True)
            logger.error(f"HTTP error {e.response.status_code} on {method} {clean_endpoint} in {duration:.3f}s")
            result = {"error": f"HTTP {e.response.status_code}: {e.response.text}"}
            # The backing API often names the offending field in its own JSON body
            # (e.g. {"code":2,"error_input":"facility_ids","message":"..."}) — surface
            # that as a field-keyed error whenever it's present, additively, so a
            # caller that only checks "error" sees no change in behavior.
            try:
                body = e.response.json()
            except ValueError:
                body = None
            error_input = body.get("error_input") if isinstance(body, dict) else None
            if isinstance(error_input, str) and error_input:
                # error_input can itself be a comma-separated list of field names
                # (e.g. "facility_id,patient_id") when more than one field is
                # offending — split so each gets its own field_errors key instead
                # of one unmatchable compound key.
                message = body.get("message", "invalid value")
                fields = [f.strip() for f in error_input.split(",") if f.strip()]
                if fields:
                    result["field_errors"] = {field: message for field in fields}
            return result

        except httpx.RequestError as e:
            # Record failed API call
            duration = time.time() - start_time
            record_api_call(self.client_id, False, clean_endpoint, method, duration)

            if retry_count < self.max_retries:
                logger.warning(f"Request failed, retrying ({retry_count + 1}/{self.max_retries}): {e}")
                await asyncio.sleep(2 ** retry_count)
                return await self._make_request(method, endpoint, params, data, retry_count + 1, auth_retried)

            logger.error(f"Request failed after {self.max_retries} retries: {e}")
            return {"error": f"Request failed: {e}"}

        except Exception as e:
            # Record failed API call. Token-refresh failures are caught by their
            # own isolated try/except above (since 96731d7) and never reach here —
            # this branch is for genuinely unexpected errors in the request/response
            # handling above (e.g. an httpx internal error, a bad response.json()).
            duration = time.time() - start_time
            record_api_call(self.client_id, False, clean_endpoint, method, duration)
            logger.error(f"Unexpected error: {e}")
            return {"error": f"Unexpected error: {e}"}
        
        finally:
            # Mark API call as completed with duration and success status
            duration = time.time() - start_time
            end_api_call(self.client_id, clean_endpoint, method, duration, api_success)
        
    async def get(self, endpoint: str, params: Optional[Dict] = None) -> Dict[str, Any]:
        """Make a GET request."""
        return await self._make_request('GET', endpoint, params=params)
        
    async def post(self, endpoint: str, data: Optional[Dict] = None, params: Optional[Dict] = None) -> Dict[str, Any]:
        """Make a POST request."""
        return await self._make_request('POST', endpoint, data=data, params=params)

    async def post_form(self, endpoint: str, data: Optional[Dict] = None, params: Optional[Dict] = None) -> Dict[str, Any]:
        """Make a POST request with an application/x-www-form-urlencoded body."""
        return await self._make_request('POST_FORM', endpoint, data=data, params=params)
        
    async def put(self, endpoint: str, data: Optional[Dict] = None, params: Optional[Dict] = None) -> Dict[str, Any]:
        """Make a PUT request."""
        return await self._make_request('PUT', endpoint, data=data, params=params)
        
    async def delete(self, endpoint: str, params: Optional[Dict] = None) -> Dict[str, Any]:
        """Make a DELETE request."""
        return await self._make_request('DELETE', endpoint, params=params)
    
    async def get_client_id(self) -> str:
        """Get the client ID from the API client."""
        return self.client_id
    
    def credential_key(self) -> str:
        """Who this client acts as, for a cache of API data shared across requests.

        This server serves many practices from one process, and record ids are
        not unique across them, so a cache keyed only by an id can answer one
        practice with another's data. The client id comes from the environment
        and is the same for every caller, so it does not separate them; the
        credential does. Like _token_cache_key, this keys on the refresh token,
        which stays the same while access tokens rotate. A bearer-auth client
        has no refresh token, so it keys on its access token. A key is per
        user, which is narrower than per practice: callers in one practice do
        not share entries, and no caller can reach another practice's.

        A CHIS caller is the exception to "the credential does": its practice is
        picked by ``X-ACCOUNT-ID``, so one token may be sent for several
        practices. Its account id is part of the key, so each practice gets its
        own entries."""
        import hashlib
        secret = self.refresh_token or self._auth_token or self._chis_session or ""
        material = f"{self.base_url}\0{self.client_id}\0{secret}\0{self._account_id or ''}"
        return hashlib.sha256(material.encode()).hexdigest()[:32]

    def _token_cache_key(self) -> str:
        # Create user-specific cache key using hash of refresh token
        # This prevents token collision between different users
        import hashlib
        token_hash = hashlib.sha256(self.refresh_token.encode()).hexdigest()[:16]
        return f"{self.client_id}:{token_hash}"



