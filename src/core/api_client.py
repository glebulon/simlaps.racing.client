"""
API Client for SimLaps server communication.

Handles lap time submissions with signed payloads for anti-cheat.
No API key required - uses embedded app secret for signing.
"""

import os
import re
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Optional

import httpx

from ..models import LapData, SessionData, SharedSessionManager, SubmissionFallbackSnapshot
from ..utils.structured_logger import Component, log_debug, log_error, log_exception, log_info, log_warning
from ..version import USER_AGENT, VERSION
from .security import (
    GameProcessStatus,
    get_app_secret,
    get_secret_source,
    is_game_running,
    is_secret_configured,
    sign_payload,
    verify_signature_locally,
)
from .track_catalog import resolve_track_key, track_slug


class SubmissionStatus(Enum):
    """Status of a lap submission."""

    SUCCESS = "success"
    ERROR = "error"
    INVALID_LAP = "invalid_lap"
    SIGNATURE_ERROR = "signature_error"
    TIMESTAMP_ERROR = "timestamp_error"
    UNAUTHORIZED = "unauthorized"
    REPLAY_REJECTED = "replay_rejected"
    RATE_LIMITED = "rate_limited"
    GAME_NOT_RUNNING = "game_not_running"
    NETWORK_ERROR = "network_error"
    PLAUSIBILITY_FAILED = "plausibility_failed"
    NO_SECRET = "no_secret"  # noqa: S105


@dataclass
class SubmissionResult:
    """Result of a lap submission attempt."""

    status: SubmissionStatus
    message: str
    lap_id: Optional[str] = None
    http_status: Optional[int] = None
    server_code: Optional[str] = None


def is_diagnostic_build() -> bool:
    """Only a separately packaged diagnostic executable can bypass game detection."""
    extraction_dir = getattr(sys, "_MEIPASS", None)
    return bool(
        getattr(sys, "frozen", False)
        and os.path.basename(sys.executable).lower() in (
            "simlapsclient-diagnostic.exe",
            "simlapsclient-diagnostic-status.exe",
        )
        and extraction_dir
        and os.path.isfile(os.path.join(extraction_dir, "simlaps-diagnostic.marker"))
    )


class APIClient:
    """
    Client for communicating with the SimLaps API.

    Uses signed payloads instead of API keys for authentication.
    All submissions are cryptographically signed with an embedded app secret.
    """

    DEFAULT_SERVER_URL = "https://simlaps.racing"
    SUBMIT_ENDPOINT = "/api/submit"
    TIMEOUT = 30.0

    def __init__(
        self,
        server_url: Optional[str] = None,
        session_manager: Optional[SharedSessionManager] = None,
    ):
        """
        Initialize API client.

        Args:
            server_url: Base URL of the SimLaps server
        """
        self.server_url = (server_url or self.DEFAULT_SERVER_URL).rstrip("/")
        self._client: Optional[httpx.AsyncClient] = None
        self._session_manager = session_manager or SharedSessionManager()

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.TIMEOUT,
                headers=self._get_headers(),
                follow_redirects=True,
            )
        return self._client

    def _get_headers(self) -> dict:
        """Get request headers."""
        return {
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "X-Client-Version": VERSION,
        }

    def set_server_url(self, server_url: str) -> None:
        """
        Set the server URL.

        Args:
            server_url: Base URL of the SimLaps server
        """
        self.server_url = server_url.rstrip("/")

    async def submit_lap(
        self,
        session: SessionData,
        lap: LapData,
        user_id: Optional[str] = None,
        submit_invalid: bool = False,
        diagnostic: bool = False,
    ) -> SubmissionResult:
        """Submit a completed lap to the server."""
        log_debug(
            Component.API,
            "submit_lap called",
            lap_time=lap.lap_time_str,
            lap_time_ms=lap.lap_time_ms,
            is_valid=lap.is_valid,
            submit_invalid=submit_invalid,
        )

        # Offline mode must remain first: no game detection, signing, or HTTP.
        if not is_secret_configured():
            log_info(
                Component.API,
                "Submission skipped: APP_SECRET not configured (offline mode)",
            )
            return SubmissionResult(
                status=SubmissionStatus.NO_SECRET,
                message="APP_SECRET not configured — running in offline mode",
            )

        if diagnostic and not is_diagnostic_build():
            return SubmissionResult(
                status=SubmissionStatus.ERROR,
                message="Synthetic submissions are only available in the diagnostic build",
            )

        # The parser's completed-lap verdict is authoritative. Graphics SHM
        # cannot distinguish contact from track cuts and must not override it.
        effective_is_valid = lap.is_valid
        log_debug(
            Component.API,
            "Effective validity",
            effective_is_valid=effective_is_valid,
        )

        # Fail closed when process detection is unavailable or ACE is stopped.
        if not diagnostic:
            game_status = is_game_running()
            log_debug(Component.API, "Game running check", game_status=game_status)
            if game_status != GameProcessStatus.RUNNING:
                log_warning(
                    Component.API,
                    "Rejected: Game not running or detection uncertain",
                )
                return SubmissionResult(
                    status=SubmissionStatus.GAME_NOT_RUNNING,
                    message="Game must be running to submit laps",
                )
        else:
            log_warning(Component.API, "Submitting synthetic diagnostic lap")

        submission_fallbacks = self._session_manager.get_submission_fallbacks(
            session.session_id,
            lap.lap_number,
        )
        final_user_id, preflight_error = self._validate_submission_preflight(
            session=session,
            effective_is_valid=effective_is_valid,
            user_id=user_id,
            submit_invalid=submit_invalid,
            submission_fallbacks=submission_fallbacks,
        )
        if preflight_error is not None:
            return preflight_error
        assert final_user_id is not None  # noqa: S101

        payload, payload_error = self._build_submission_payload(
            session=session,
            lap=lap,
            final_user_id=final_user_id,
            effective_is_valid=effective_is_valid,
            submission_fallbacks=submission_fallbacks,
        )
        if payload_error is not None:
            return payload_error
        assert payload is not None  # noqa: S101

        signed_payload = sign_payload(payload)
        local_sig_valid = verify_signature_locally(signed_payload)
        log_debug(
            Component.API,
            "Signature computed",
            local_verifies=local_sig_valid,
            secret_source=get_secret_source(),
            secret_len=len(get_app_secret()),
            sig_data=(
                f"{signed_payload['_timestamp']}:{signed_payload['_nonce']}:"
                f"{payload.get('userId')}:{payload.get('trackId')}:{payload.get('time')}"
            ),
            signature_prefix=signed_payload["_signature"][:12],
        )
        log_debug(
            Component.API,
            "Sending submission",
            server_url=f"{self.server_url}{self.SUBMIT_ENDPOINT}",
            payload_keys=list(signed_payload.keys()),
        )

        transport_result = await self._send_submission(signed_payload)
        if isinstance(transport_result, SubmissionResult):
            return transport_result
        result = self._map_submission_response(transport_result, signed_payload)
        result.http_status = transport_result.status_code
        if transport_result.status_code >= 400:
            try:
                error_data = transport_result.json()
            except (ValueError, KeyError, TypeError):
                error_data = {}
            if isinstance(error_data, dict):
                code = error_data.get("code")
                if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code):
                    result.server_code = code
        log_info(
            Component.API,
            "Lap submission HTTP result",
            http_status=result.http_status,
            server_code=result.server_code,
            submission_status=result.status.value,
        )
        return result

    def _validate_submission_preflight(
        self,
        *,
        session: SessionData,
        effective_is_valid: bool,
        user_id: Optional[str],
        submit_invalid: bool,
        submission_fallbacks: Optional[SubmissionFallbackSnapshot],
    ) -> tuple[Optional[str], Optional[SubmissionResult]]:
        """Validate submission policy and resolve the authoritative user."""
        if not effective_is_valid and not submit_invalid:
            log_debug(
                Component.API,
                "Rejected: Invalid lap and submit_invalid=False",
            )
            return (
                None,
                SubmissionResult(
                    status=SubmissionStatus.INVALID_LAP,
                    message="Lap was invalidated (penalty or off-track)",
                ),
            )

        final_user_id = user_id or session.player_id or (
            submission_fallbacks.player_id if submission_fallbacks is not None else None
        )
        log_debug(
            Component.API,
            "User ID resolution",
            user_id=user_id,
            session_player_id=session.player_id,
            shared_steam_id=(submission_fallbacks.player_id if submission_fallbacks is not None else None),
            final_user_id=final_user_id,
        )
        if not final_user_id:
            log_warning(Component.API, "Rejected: No user ID")
            return (
                None,
                SubmissionResult(
                    status=SubmissionStatus.ERROR,
                    message="No Steam ID detected - please start a session in game",
                ),
            )
        return final_user_id, None

    def _build_submission_payload(
        self,
        *,
        session: SessionData,
        lap: LapData,
        final_user_id: str,
        effective_is_valid: bool,
        submission_fallbacks: Optional[SubmissionFallbackSnapshot],
    ) -> tuple[Optional[Dict[str, Any]], Optional[SubmissionResult]]:
        """Build the source-aware unsigned payload without changing precedence."""
        effective_track = (
            session.track
            if session.track and session.track != "Unknown"
            else (submission_fallbacks.track if submission_fallbacks is not None else session.track)
        )
        effective_car = (
            session.car
            if session.car and session.car != "Unknown"
            else (
                submission_fallbacks.car_model
                if submission_fallbacks is not None and submission_fallbacks.car_model
                else session.car
            )
        )
        effective_session_id = session.session_id
        effective_session_type = (
            session.session_type
            if session.session_type and session.session_type != "Unknown"
            else (
                submission_fallbacks.session_type
                if submission_fallbacks is not None
                else session.session_type
            )
        )
        effective_game_version = (
            session.game_version
            if session.game_version and session.game_version != "Unknown"
            else (
                submission_fallbacks.game_version
                if submission_fallbacks is not None
                else session.game_version
            )
        )

        track_id = self._normalize_track_id(effective_track)
        log_debug(
            Component.API,
            "Track normalization",
            effective_track=effective_track,
            track_id=track_id,
            car=effective_car,
            lap_time_ms=lap.lap_time_ms,
            shared_lap_time_ms=(
                submission_fallbacks.last_lap_time_ms if submission_fallbacks is not None else None
            ),
        )

        # The parser's lap time is authoritative. SHM is only a missing-time
        # fallback because its session-global value can still describe lap N-1.
        final_time_candidate: Any = lap.lap_time_ms
        if (
            not isinstance(final_time_candidate, (int, float)) or int(final_time_candidate) <= 0
        ) and submission_fallbacks is not None:
            final_time_candidate = submission_fallbacks.last_lap_time_ms

        if not isinstance(final_time_candidate, (int, float)):
            log_debug(Component.API, "Rejected: Lap time unavailable")
            return None, SubmissionResult(
                status=SubmissionStatus.INVALID_LAP,
                message="Invalid lap time (missing or non-numeric)",
            )

        final_time = int(final_time_candidate)
        if final_time <= 0:
            log_debug(
                Component.API,
                "Rejected: Invalid lap time",
                final_time=final_time,
            )
            return None, SubmissionResult(
                status=SubmissionStatus.INVALID_LAP,
                message="Invalid lap time (<= 0)",
            )

        payload: Dict[str, Any] = {
            "userId": final_user_id,
            "trackId": track_id,
            "carId": effective_car,
            "time": final_time,
            "sessionId": effective_session_id,
            "sessionType": effective_session_type,
            "gameVersion": effective_game_version,
            "tires": lap.tyre_compound,
            "valid": effective_is_valid,
        }

        sector_payload: Dict[str, Any] = {
            "sector1": lap.sector1_ms,
            "sector2": lap.sector2_ms,
            "sector3": lap.sector3_ms,
        }
        if submission_fallbacks is not None:
            for field_name, fallback in (
                ("sector1", submission_fallbacks.sector1_ms),
                ("sector2", submission_fallbacks.sector2_ms),
                ("sector3", submission_fallbacks.sector3_ms),
            ):
                value = sector_payload[field_name]
                if not isinstance(value, (int, float)) or int(value) <= 0:
                    sector_payload[field_name] = fallback

        for field_name, value in sector_payload.items():
            if value is not None and int(value) > 0:
                payload[field_name] = int(value)

        # SHM's per-lap fuel is authoritative; parsed log fuel is the fallback.
        fuel_used_value = (
            submission_fallbacks.fuel_consumed_lap
            if submission_fallbacks is not None
            else None
        )
        if fuel_used_value is None:
            fuel_used_value = lap.fuel_used
        if fuel_used_value is not None:
            try:
                fuel_value = float(fuel_used_value)
                if fuel_value >= 0:
                    payload["fuelUsed"] = fuel_value
            except (ValueError, TypeError):
                pass

        if session.setup_notes:
            setup_notes = session.setup_notes.strip()
            if setup_notes:
                payload["setupNotes"] = setup_notes

        return payload, None

    async def _send_submission(
        self,
        signed_payload: Dict[str, Any],
    ) -> httpx.Response | SubmissionResult:
        """Perform HTTP transport and map transport-level exceptions."""
        try:
            client = await self._get_client()
            return await client.post(
                f"{self.server_url}{self.SUBMIT_ENDPOINT}",
                json=signed_payload,
            )
        except httpx.NetworkError as exc:
            log_error(Component.API, "Network error", error=str(exc))
            return SubmissionResult(
                status=SubmissionStatus.NETWORK_ERROR,
                message=f"Network error: {str(exc)}",
            )
        except httpx.TimeoutException:
            log_error(Component.API, "Request timeout")
            return SubmissionResult(
                status=SubmissionStatus.NETWORK_ERROR,
                message="Request timed out",
            )
        except (RuntimeError, OSError, ConnectionError) as exc:
            log_exception(Component.API, "API exception", exc)
            return SubmissionResult(
                status=SubmissionStatus.ERROR,
                message=f"Unexpected error: {str(exc)}",
            )

    def _map_submission_response(
        self,
        response: httpx.Response,
        signed_payload: Dict[str, Any],
    ) -> SubmissionResult:
        """Map an HTTP response to the stable public result contract."""
        try:
            parsed = response.json()
            error_data = parsed if isinstance(parsed, dict) else {}
        except (ValueError, KeyError, TypeError):
            error_data = {}
        log_debug(
            Component.API,
            "Response status",
            status_code=response.status_code,
        )

        if response.status_code == 201:
            log_info(Component.API, "SUCCESS", lap_id=error_data.get("id"))
            return SubmissionResult(
                status=SubmissionStatus.SUCCESS,
                message="Lap submitted successfully",
                lap_id=error_data.get("id"),
            )
        if response.status_code == 401:
            code = error_data.get("code")
            log_warning(
                Component.API,
                "401 submission rejected",
                status_code=response.status_code,
                server_code=code if code in (
                    "SIGNATURE_INVALID", "TIMESTAMP_EXPIRED", "SIGNED_PAYLOAD_REQUIRED",
                    "API_KEY_REQUIRED", "API_KEY_INVALID",
                ) else None,
            )
            if code == "SIGNATURE_INVALID":
                return SubmissionResult(
                    status=SubmissionStatus.SIGNATURE_ERROR,
                    message="Invalid signature - check client signing secret and build",
                )
            if code == "TIMESTAMP_EXPIRED":
                return SubmissionResult(
                    status=SubmissionStatus.TIMESTAMP_ERROR,
                    message="Request timestamp expired - check system clock and connection delay",
                )
            if code == "SIGNED_PAYLOAD_REQUIRED":
                return SubmissionResult(
                    status=SubmissionStatus.UNAUTHORIZED,
                    message="Signed payload missing or incomplete - update the client",
                )
            if code in ("API_KEY_REQUIRED", "API_KEY_INVALID"):
                return SubmissionResult(
                    status=SubmissionStatus.UNAUTHORIZED,
                    message="Legacy API key authentication rejected - use a signed client",
                )
            return SubmissionResult(
                status=SubmissionStatus.UNAUTHORIZED,
                message="Submission unauthorized - server did not confirm a signature error",
            )
        if response.status_code == 409:
            error_msg = error_data.get("error", "Conflict")
            if error_data.get("code") == "NONCE_REUSED" or (
                isinstance(error_msg, str) and ("nonce" in error_msg.lower() or "replay" in error_msg.lower())
            ):
                return SubmissionResult(
                    status=SubmissionStatus.REPLAY_REJECTED,
                    message="Replay attack detected - submission rejected",
                )
            return SubmissionResult(
                status=SubmissionStatus.ERROR,
                message="Duplicate lap already exists",
            )
        if response.status_code == 429:
            return SubmissionResult(
                status=SubmissionStatus.RATE_LIMITED,
                message="Too many submissions - please wait",
            )
        if response.status_code == 422:
            error_msg = error_data.get("error", "Plausibility check failed")
            log_debug(
                Component.API,
                "422 plausibility error",
                error_data=error_data,
                payload_sent=signed_payload,
            )
            return SubmissionResult(
                status=SubmissionStatus.PLAUSIBILITY_FAILED,
                message=f"Lap rejected: {error_msg}",
            )
        if response.status_code == 400:
            error_msg = error_data.get("error", "Validation error")
            log_debug(
                Component.API,
                "400 validation error",
                error_data=error_data,
                payload_sent=signed_payload,
            )
            if isinstance(error_msg, list):
                error_msg = "; ".join(str(error) for error in error_msg)
            return SubmissionResult(
                status=SubmissionStatus.ERROR,
                message=f"Validation error: {error_msg}",
            )
        if 400 <= response.status_code < 500:
            try:
                error_data = response.json()
            except (ValueError, KeyError, TypeError):
                error_data = {"error": response.text}
            log_debug(
                Component.API,
                "4XX client error",
                status_code=response.status_code,
                error_data=error_data,
                payload_sent=signed_payload,
                headers=dict(response.headers),
            )
            error_msg = error_data.get("error", "Client error") if isinstance(error_data, dict) else str(error_data)
            if isinstance(error_msg, list):
                error_msg = "; ".join(str(error) for error in error_msg)
            return SubmissionResult(
                status=SubmissionStatus.ERROR,
                message=f"Client error {response.status_code}: {error_msg}",
            )
        return SubmissionResult(
            status=SubmissionStatus.ERROR,
            message=f"Server error: {response.status_code}",
        )

    # Session-type words the game appends to track descriptions. Stripped
    # before the catalog retry so e.g. "Spa Francorchamps Race" still
    # resolves to the canonical key. Longest first.
    _SESSION_SUFFIXES = (
        "_time_attack_practice",
        "_time_attack",
        "_race_race",
        "_race",
        "_practice",
        "_qualifying",
        "_qualify",
        "_hotlap",
        "_drift",
        "_gp",
    )

    # Server-canonical track IDs that differ from local catalog keys/aliases.
    # The database is authoritative for trackId: the catalog is a telemetry
    # corner-profile index whose keys and aliases do not always match the
    # server's distinct track IDs (e.g. catalog key "nurburgring_gp" is
    # "nurburgring_gp_strecke" server-side, and "nurburgring_24h" is a
    # nordschleife alias locally but a separate track server-side).
    _TRACK_ID_OVERRIDES = {
        "nurburgring_gp": "nurburgring_gp_strecke",
        "nurburgring_gp_strecke": "nurburgring_gp_strecke",
        "nurburgring_24h": "nurburgring_24h",
        "nurburgring_sprint": "nurburgring_sprint",
        "nurburgring_touristenfahrten": "nurburgring_touristenfahrten",
        "donington_park": "donington_park",
        "red_bull_ring_national": "red_bull_ring_national",
    }

    def _normalize_track_id(self, track_name: str) -> str:
        """Normalize a raw track name to the canonical server track ID.

        Resolution order:
          1. Server-ID override (DB-authoritative names that differ from
             catalog keys/aliases).
          2. Exact catalog key/alias match -> canonical key, so
             "Spa-Francorchamps", "spa_francorchamps" and
             "Circuit de Spa Francorchamps" all become
             "circuit_de_spa_francorchamps".
          3. Session-type suffix stripped, override + catalog retried.
          4. Deterministic slug fallback for unknown tracks.
        """
        slug = track_slug(track_name)
        if slug in self._TRACK_ID_OVERRIDES:
            return self._TRACK_ID_OVERRIDES[slug]

        key = resolve_track_key(track_name)
        if key:
            return self._TRACK_ID_OVERRIDES.get(key, key)

        for suffix in self._SESSION_SUFFIXES:
            if slug.endswith(suffix):
                slug = slug[: -len(suffix)]
                break
        if slug in self._TRACK_ID_OVERRIDES:
            return self._TRACK_ID_OVERRIDES[slug]
        stripped_key = resolve_track_key(slug)
        if stripped_key:
            return self._TRACK_ID_OVERRIDES.get(stripped_key, stripped_key)
        return slug

    async def test_connection(self) -> tuple[bool, str]:
        """
        Test connection to the server AND verify secret.

        Returns:
            Tuple of (success, message)
        """
        if not is_secret_configured():
            return False, "APP_SECRET not configured — running in offline mode"

        try:
            client = await self._get_client()

            # First, test basic connectivity
            response = await client.get(f"{self.server_url}/api/tracks")
            if response.status_code != 200 and not (300 <= response.status_code < 400):
                return False, f"Server returned status {response.status_code}"

            # Now test the secret
            secret_ok, secret_msg = await self.test_secret()
            if not secret_ok:
                return False, f"Connected but {secret_msg}"

            return True, "Connected and secret verified"

        except httpx.NetworkError as e:
            return False, f"Network error: {str(e)}"
        except httpx.TimeoutException:
            return False, "Connection timed out"
        except (RuntimeError, OSError, ConnectionError) as e:
            return False, f"Error: {str(e)}"

    async def test_secret(self) -> tuple[bool, str]:
        """
        Test if the embedded secret matches the server's secret.

        Returns:
            Tuple of (success, message)
        """
        if not is_secret_configured():
            return False, "APP_SECRET not configured — running in offline mode"

        try:
            log_debug(Component.API, "test_secret called")
            from .security import create_signature, generate_nonce, get_app_secret, get_timestamp

            # Log only that the secret is present and its length; never log the value
            secret = get_app_secret()
            log_debug(
                Component.API,
                "get_app_secret result",
                secret_configured=bool(secret),
                secret_len=len(secret),
                secret_source=get_secret_source(),
            )

            # Create a test signature with known test values
            timestamp = get_timestamp()
            nonce = generate_nonce()
            log_debug(Component.API, "timestamp", timestamp=timestamp, nonce=nonce[:8])

            # Sign with test payload (must match server expectations)
            signature = create_signature(
                timestamp=timestamp,
                nonce=nonce,
                user_id="test",
                track_id="test",
                lap_time=0,
            )
            log_debug(Component.API, "signature", signature=signature[:20])

            # Send to test endpoint
            client = await self._get_client()
            response = await client.post(
                f"{self.server_url}/api/test-secret",
                json={
                    "_timestamp": timestamp,
                    "_nonce": nonce,
                    "_signature": signature,
                },
            )

            if response.status_code == 200:
                data = response.json()
                if data.get("valid"):
                    return True, "Secret verified"
                else:
                    return False, data.get("error", "Unknown error")
            elif response.status_code == 401:
                return False, "secret mismatch - rebuild client with correct secret"
            elif response.status_code == 500:
                data = response.json()
                return False, data.get("error", "Server error")
            else:
                return False, f"Unexpected status {response.status_code}"

        except (RuntimeError, OSError, ConnectionError, ValueError) as e:
            log_error(Component.API, "test_secret error", error=str(e))
            return False, f"Error testing secret: {str(e)}"

    async def check_for_updates(self) -> dict:
        """
        Check for client updates.

        Returns:
            Dict with update info or empty dict if no update.
        """
        try:
            client = await self._get_client()
            response = await client.get(f"{self.server_url}/api/version")

            if response.status_code == 200:
                data = response.json()
                latest_version = data.get("latestClientVersion")

                if latest_version:
                    # Parse versions
                    try:
                        current_parts = [int(x) for x in VERSION.split(".")]
                        latest_parts = [int(x) for x in latest_version.split(".")]

                        # Compare
                        is_newer = False
                        for i in range(3):
                            c = current_parts[i] if i < len(current_parts) else 0
                            l = latest_parts[i] if i < len(latest_parts) else 0  # noqa: E741
                            if l > c:
                                is_newer = True
                                break
                            if l < c:
                                break

                        if is_newer:
                            return {
                                "available": True,
                                "version": latest_version,
                                "min_version": data.get("minClientVersion"),
                            }
                    except (ValueError, IndexError):
                        pass

            return {"available": False}
        except httpx.NetworkError as e:
            log_error(Component.API, "Update check failed", error=str(e))
            return {"available": False}
        except (RuntimeError, OSError, ConnectionError) as e:
            log_error(Component.API, "Update check failed", error=str(e))
            return {"available": False}

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self):
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.close()
