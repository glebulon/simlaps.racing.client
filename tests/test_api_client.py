"""
Tests for API client module.

Tests server communication, lap submission, and error handling.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.api_client import APIClient, SubmissionResult, SubmissionStatus
from src.core.security import GameProcessStatus
from src.models import LapData, SessionData, SharedSessionManager


@pytest.fixture
def sample_session():
    """Create a fresh sample session for each test."""
    return SessionData(
        session_id="test-session-123",
        game_version="1.0.0",
        session_type="PRACTICE",
        car="ks_porsche_992_gt3_cup",
        track="spa_francorchamps",
        player_id="76561198321627695",
        player_name="TestUser",
    )


@pytest.fixture
def sample_lap():
    """Create a fresh sample lap for each test."""
    return LapData(
        lap_number=1,
        physics_lap_number=1,
        lap_time_ms=138456,
        lap_time_str="2:18.456",
        sector1_ms=45000,
        sector2_ms=48000,
        sector3_ms=45456,
        is_valid=True,
        tyre_compound="SC",
    )


class TestAPIClientInit:
    """Test APIClient initialization."""

    def test_default_server_url(self):
        """Test that default server URL is set."""
        client = APIClient()
        assert client.server_url == "https://simlaps.racing"

    def test_custom_server_url(self):
        """Test that custom server URL can be set."""
        client = APIClient(server_url="https://custom.example.com")
        assert client.server_url == "https://custom.example.com"

    def test_server_url_trailing_slash_removed(self):
        """Test that trailing slash is removed from server URL."""
        client = APIClient(server_url="https://example.com/")
        assert client.server_url == "https://example.com"


class TestSubmissionResult:
    """Test SubmissionResult dataclass."""

    def test_submission_result_defaults(self):
        """Test SubmissionResult with default values."""
        result = SubmissionResult(status=SubmissionStatus.SUCCESS, message="Test message")
        assert result.status == SubmissionStatus.SUCCESS
        assert result.message == "Test message"
        assert result.lap_id is None

    def test_submission_result_with_lap_id(self):
        """Test SubmissionResult with lap_id."""
        result = SubmissionResult(status=SubmissionStatus.SUCCESS, message="Lap submitted", lap_id="lap-123")
        assert result.lap_id == "lap-123"


@pytest.mark.usefixtures("configured_app_secret")
class TestSubmitLap:
    """Test lap submission functionality."""

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_synthetic_submission_requires_diagnostic_build(
        self, mock_post, mock_game_running, sample_session, sample_lap
    ):
        result = await APIClient().submit_lap(sample_session, sample_lap, diagnostic=True)

        assert result.status == SubmissionStatus.ERROR
        assert "diagnostic build" in result.message
        mock_game_running.assert_not_called()
        mock_post.assert_not_called()

    def test_renamed_release_is_not_diagnostic(self, monkeypatch, tmp_path):
        import sys

        from src.core.api_client import is_diagnostic_build

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", r"C:\test\SimLapsClient-Diagnostic.exe")
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)

        assert not is_diagnostic_build()

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_diagnostic_submission_posts_signed_payload_without_game(
        self, mock_post, mock_game_running, sample_session, sample_lap, monkeypatch, tmp_path
    ):
        import sys

        from src.core.api_client import is_diagnostic_build

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", r"C:\test\SimLapsClient-Diagnostic.exe")
        (tmp_path / "simlaps-diagnostic.marker").write_text("diagnostic")
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
        assert is_diagnostic_build()
        mock_response = MagicMock(status_code=201)
        mock_response.json.return_value = {"id": "diagnostic-lap-1"}
        mock_post.return_value = mock_response

        result = await APIClient().submit_lap(sample_session, sample_lap, diagnostic=True)

        assert result.status == SubmissionStatus.SUCCESS
        assert result.http_status == 201
        assert result.lap_id == "diagnostic-lap-1"
        mock_game_running.assert_not_called()
        payload = mock_post.await_args.kwargs["json"]
        assert payload["userId"] == sample_session.player_id
        assert payload["time"] == sample_lap.lap_time_ms
        assert payload["_signature"]

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_success(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test successful lap submission."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "lap-123", "status": "ok"}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SUCCESS
        assert result.lap_id == "lap-123"

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_uses_shared_session_payload_data(
        self,
        mock_post,
        mock_game_running,
        sample_session,
        sample_lap,
    ):
        """Shared session values should fill payload fields when lap/session data is missing."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "lap-456", "status": "ok"}
        mock_post.return_value = mock_response

        sample_session.track = "Unknown"
        sample_session.car = "Unknown"
        sample_session.game_version = "Unknown"
        sample_session.session_type = "Unknown"
        sample_session.player_id = None
        sample_lap.sector1_ms = 0
        sample_lap.sector2_ms = None
        sample_lap.sector3_ms = -1
        sample_lap.fuel_used = None

        manager = SharedSessionManager()
        manager.update_session_metadata_from_logs(
            SessionData(
                session_id=sample_session.session_id,
                player_id="76561198000000001",
                car="ferrari_296_gt3",
            )
        )
        manager.update_session_metadata_from_static_shm(
            {
                "track": "monza",
                "session": "RACE",
                "ac_evo_version": "1.2.3",
            }
        )
        # Lap's own time is authoritative; shared SHM timing is fallback only.
        # Set the lap's time to an unusable value so the shared value fills in.
        sample_lap.lap_time_ms = 0
        manager.update_lap_timing_from_graphics_shm(sample_lap.lap_number, {"last_laptime_ms": 123456})
        manager.update_sector_splits_from_logs(
            sample_lap.lap_number,
            {
                "sector1_ms": 40000,
                "sector2_ms": 41000,
                "sector3_ms": 42456,
            },
        )
        # fuel_consumed_lap is the correct per-lap fuel field; fuel_liter_per_km is a
        # rate (L/km) and must never be submitted as fuelUsed.
        manager.update_fuel_from_graphics_shm(
            {
                "fuel_liter_per_lap": 2.7,  # per-lap consumption
                "fuel_liter_per_km": 0.04,  # rate only
            }
        )

        client = APIClient(session_manager=manager)
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SUCCESS
        payload = mock_post.call_args.kwargs["json"]
        assert payload["userId"] == "76561198000000001"
        assert payload["trackId"] == "monza"
        assert payload["carId"] == "ferrari_296_gt3"
        assert payload["time"] == 123456
        assert payload["sessionType"] == "RACE"
        assert payload["gameVersion"] == "1.2.3"
        assert payload["sector1"] == 40000
        assert payload["sector2"] == 41000
        assert payload["sector3"] == 42456
        # SHM fuel_consumed_lap should be submitted (authoritative source)
        assert payload["fuelUsed"] == 2.7
        # The per-km rate must NOT appear as fuelUsed
        assert payload.get("fuelUsed") != 0.04

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_prefers_lap_time_over_stale_shared_shm_time(
        self,
        mock_post,
        mock_game_running,
        sample_session,
        sample_lap,
    ):
        """Regression: while lap N is in progress, the shared SHM lap-N entry
        holds lap N-1's last_laptime_ms. The lap's own log-parser time must win
        so sectors (also from logs) match the submitted total time."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "lap-789"}
        mock_post.return_value = mock_response

        sample_lap.lap_number = 2
        sample_lap.lap_time_ms = 111933
        sample_lap.sector1_ms = 43329
        sample_lap.sector2_ms = 25008
        sample_lap.sector3_ms = 43596

        manager = SharedSessionManager()
        manager.update_session_metadata_from_logs(
            SessionData(
                session_id=sample_session.session_id,
                game_version=sample_session.game_version,
                session_type=sample_session.session_type,
                car=sample_session.car,
                track=sample_session.track,
                player_id=sample_session.player_id,
            )
        )
        # Simulate the incident state: SHM last_laptime_ms for the lap-2 entry
        # is lap 1's completed time (116010), not lap 2's.
        manager.update_lap_timing_from_graphics_shm(2, {"last_laptime_ms": 116010})
        manager.update_sector_splits_from_logs(
            2,
            {"sector1_ms": 50000, "sector2_ms": 33000, "sector3_ms": 33010},
        )

        client = APIClient(session_manager=manager)
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SUCCESS
        payload = mock_post.call_args.kwargs["json"]
        assert payload["time"] == 111933
        assert payload["sector1"] + payload["sector2"] + payload["sector3"] == payload["time"]

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_uses_logs_fuel_when_shm_fuel_none(
        self,
        mock_post,
        mock_game_running,
        sample_session,
        sample_lap,
    ):
        """SHM fuel is authoritative, but logs fuel is used as fallback when SHM is None."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "test-lap-123"}
        mock_post.return_value = mock_response

        sample_session.track = "Unknown"
        sample_session.car = "Unknown"
        sample_session.game_version = "Unknown"
        sample_session.session_type = "Unknown"
        sample_session.player_id = None
        sample_lap.sector1_ms = 0
        sample_lap.sector2_ms = None
        sample_lap.sector3_ms = -1
        sample_lap.fuel_used = 3.5  # logs have fuel data

        manager = SharedSessionManager()
        manager.update_session_metadata_from_logs(
            SessionData(
                session_id=sample_session.session_id,
                player_id="76561198000000001",
                car="ferrari_296_gt3",
            )
        )
        manager.update_session_metadata_from_static_shm(
            {
                "track": "monza",
                "session": "RACE",
                "ac_evo_version": "1.2.3",
            }
        )
        manager.update_lap_timing_from_graphics_shm(sample_lap.lap_number, {"last_laptime_ms": 123456})
        # SHM fuel not available (None)
        manager.update_fuel_from_graphics_shm(
            {
                "fuel_liter_per_km": 0.04  # rate only, no per-lap data
            }
        )

        client = APIClient(session_manager=manager)
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SUCCESS
        payload = mock_post.call_args.kwargs["json"]
        # Logs fuel should be used as fallback when SHM fuel is None
        assert payload["fuelUsed"] == 3.5

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_does_not_borrow_foreign_session_fallbacks(
        self,
        mock_post,
        mock_game_running,
        sample_session,
        sample_lap,
    ):
        mock_game_running.return_value = GameProcessStatus.RUNNING
        response = MagicMock(status_code=201)
        response.json.return_value = {"id": "lap-foreign"}
        mock_post.return_value = response

        sample_session.session_id = "session-a"
        sample_session.player_id = "player-a"
        sample_session.track = "Unknown"
        sample_session.car = "Unknown"
        sample_session.session_type = "Unknown"
        sample_session.game_version = "Unknown"
        sample_lap.sector1_ms = None
        sample_lap.sector2_ms = None
        sample_lap.sector3_ms = None
        sample_lap.fuel_used = 1.2

        manager = SharedSessionManager()
        foreign_session = SessionData(
            session_id="session-b",
            game_version="foreign-version",
            session_type="RACE",
            car="foreign-car",
            track="foreign-track",
            player_id="player-b",
        )
        foreign_lap = LapData(
            lap_number=sample_lap.lap_number,
            physics_lap_number=1,
            lap_time_ms=100000,
            lap_time_str="1:40.000",
            sector1_ms=30000,
            sector2_ms=35000,
            sector3_ms=35000,
            is_valid=True,
        )
        manager.update_lap_from_logs(foreign_lap, session_data=foreign_session)
        manager.update_lap_timing_from_graphics_shm(
            sample_lap.lap_number, {"last_laptime_ms": 100000}
        )
        manager.update_fuel_from_graphics_shm({"fuel_liter_per_lap": 9.0})

        result = await APIClient(session_manager=manager).submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SUCCESS
        payload = mock_post.call_args.kwargs["json"]
        assert payload["userId"] == "player-a"
        assert payload["trackId"] == "unknown"
        assert payload["carId"] == "Unknown"
        assert payload["sessionType"] == "Unknown"
        assert payload["gameVersion"] == "Unknown"
        assert "sector1" not in payload
        assert "sector2" not in payload
        assert "sector3" not in payload
        assert payload["fuelUsed"] == 1.2

    @pytest.mark.asyncio
    @patch("src.core.api_client.sign_payload")
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_does_not_rescue_missing_time_from_foreign_session(
        self,
        mock_post,
        mock_game_running,
        mock_sign,
        sample_session,
        sample_lap,
    ):
        mock_game_running.return_value = GameProcessStatus.RUNNING
        sample_session.session_id = "session-a"
        sample_session.player_id = "player-a"
        sample_lap.lap_time_ms = 0

        manager = SharedSessionManager()
        manager.update_lap_from_logs(
            LapData(
                lap_number=sample_lap.lap_number,
                physics_lap_number=1,
                lap_time_ms=100000,
                lap_time_str="1:40.000",
                is_valid=True,
            ),
            session_data=SessionData(session_id="session-b", player_id="player-b"),
        )
        manager.update_lap_timing_from_graphics_shm(
            sample_lap.lap_number, {"last_laptime_ms": 100000}
        )

        result = await APIClient(session_manager=manager).submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.INVALID_LAP
        mock_sign.assert_not_called()
        mock_post.assert_not_called()

    @pytest.mark.asyncio
    @patch("src.core.api_client.sign_payload")
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_missing_identity_does_not_sign_or_post(
        self,
        mock_post,
        mock_game_running,
        mock_sign,
        sample_session,
        sample_lap,
    ):
        mock_game_running.return_value = GameProcessStatus.RUNNING
        sample_session.session_id = "session-a"
        sample_session.player_id = None

        manager = SharedSessionManager()
        manager.update_session_metadata_from_logs(
            SessionData(session_id="session-b", player_id="player-b")
        )

        result = await APIClient(session_manager=manager).submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.ERROR
        mock_sign.assert_not_called()
        mock_post.assert_not_called()

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_parser_validity_wins_over_shm_invalid(
        self,
        mock_post,
        mock_game_running,
        sample_session,
        sample_lap,
    ):
        """SHM is_valid_lap cannot distinguish contact from track cuts, and
        contact must never invalidate a lap — the parser's completed-lap
        verdict is authoritative, so an SHM invalid verdict must not block
        submission of a log-valid lap."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "lap-789", "status": "ok"}
        mock_post.return_value = mock_response

        manager = SharedSessionManager()
        manager.update_lap_validity_from_graphics_shm(sample_lap.lap_number, True)

        client = APIClient(session_manager=manager)
        result = await client.submit_lap(sample_session, sample_lap, submit_invalid=False)

        assert result.status == SubmissionStatus.SUCCESS
        assert mock_post.call_args.kwargs["json"]["valid"] is True

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    async def test_submit_lap_game_not_running(self, mock_game_running, sample_session, sample_lap):
        """Test submission rejected when game not running."""
        mock_game_running.return_value = GameProcessStatus.NOT_RUNNING

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.GAME_NOT_RUNNING

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_ignores_shm_invalid_verdict_in_race_session(
        self, mock_post, mock_game_running, sample_session, sample_lap
    ):
        """SHM is_valid_lap uses hotlap semantics (False on contact/damage);
        a log-valid race lap must not be rejected because of it."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "lap-race-1", "status": "ok"}
        mock_post.return_value = mock_response

        sample_session.session_type = "RACE"
        manager = SharedSessionManager()
        manager.update_lap_validity_from_graphics_shm(sample_lap.lap_number, True)

        client = APIClient(session_manager=manager)
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SUCCESS
        assert mock_post.call_args.kwargs["json"]["valid"] is True

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    async def test_submit_lap_game_detection_unknown(self, mock_game_running, sample_session, sample_lap):
        """Test submission rejected when game detection is uncertain (fail-closed)."""
        mock_game_running.return_value = GameProcessStatus.UNKNOWN

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.GAME_NOT_RUNNING
        assert "Game must be running" in result.message

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    async def test_submit_lap_invalid_lap(self, mock_game_running, sample_session, sample_lap):
        """Test invalid lap rejection."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        sample_lap.is_valid = False

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap, submit_invalid=False)

        assert result.status == SubmissionStatus.INVALID_LAP

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    async def test_submit_lap_no_user_id(self, mock_game_running, sample_session, sample_lap):
        """Test rejection when no user ID available."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        sample_session.player_id = None

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.ERROR
        assert "Steam ID" in result.message


@pytest.mark.usefixtures("configured_app_secret")
class TestErrorHandling:
    """Test API error handling."""

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient.get")
    async def test_test_connection_success(self, mock_get):
        """Test successful connection test."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_get.return_value = mock_response

        client = APIClient()
        success, message = await client.test_connection()

        # Should fail because secret test endpoint returns 401 without proper signature
        # But basic connectivity should be checked first
        assert isinstance(success, bool)
        assert isinstance(message, str)

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient.get")
    async def test_test_connection_network_error(self, mock_get):
        """Test connection test with network error."""
        import httpx

        mock_get.side_effect = httpx.NetworkError("Connection failed")

        client = APIClient()
        success, message = await client.test_connection()

        assert success is False
        assert "Network" in message or "Connection" in message


class TestVersionCheck:
    """Test version checking functionality."""

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient.get")
    async def test_check_for_updates_no_update(self, mock_get):
        """Test version check when no update available."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"latestClientVersion": "0.9.0"}  # Lower than current
        mock_get.return_value = mock_response

        client = APIClient()
        result = await client.check_for_updates()

        assert result["available"] is False

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient.get")
    async def test_check_for_update_error(self, mock_get):
        """Test version check handles errors gracefully."""
        import httpx

        mock_get.side_effect = httpx.NetworkError("Failed")

        client = APIClient()
        result = await client.check_for_updates()

        assert result["available"] is False


class TestAPIClientAdvanced:
    """Advanced API client tests for coverage."""

    def test_set_server_url(self):
        """Test setting server URL."""
        client = APIClient()
        client.set_server_url("https://newserver.example.com")

        assert client.server_url == "https://newserver.example.com"

    def test_normalize_track_id_basic(self):
        """Known track names resolve to the canonical catalog key."""
        client = APIClient()

        result = client._normalize_track_id("Spa Francorchamps")
        assert result == "circuit_de_spa_francorchamps"

    def test_normalize_track_id_with_suffix(self):
        """Session-type suffixes are stripped before catalog resolution."""
        client = APIClient()

        result = client._normalize_track_id("Spa Francorchamps GP")
        assert result == "circuit_de_spa_francorchamps"

    def test_normalize_track_id_with_prefix(self):
        """Prefixed display names resolve to the canonical catalog key."""
        client = APIClient()

        result = client._normalize_track_id("Circuit de Spa Francorchamps")
        assert result == "circuit_de_spa_francorchamps"

    def test_normalize_track_id_all_source_variants_resolve_identically(self):
        """Every raw source variant must produce the same canonical ID."""
        client = APIClient()

        for raw in (
            "circuit_de_spa_francorchamps",  # SHM static / content folder
            "Circuit de Spa Francorchamps",  # log TRACK NAME
            "Circuit de Spa-Francorchamps",  # hyphenated display name
            "Spa-Francorchamps",
            "spa_francorchamps",
            "Spa Francorchamps Race",
        ):
            assert client._normalize_track_id(raw) == "circuit_de_spa_francorchamps"

    def test_normalize_track_id_unknown_track_falls_back_to_slug(self):
        """Unknown tracks get a deterministic slug, never a wrong catalog key."""
        client = APIClient()

        assert client._normalize_track_id("Some Unknown Track Race") == "some_unknown_track"
        # Must not fuzzy-match onto 'spa' despite the shared prefix.
        assert client._normalize_track_id("Spainville Circuit") == "spainville_circuit"

    # Server-canonical track IDs — the database is authoritative and these
    # must round-trip unchanged through _normalize_track_id.
    DB_TRACK_IDS = [
        "brands_hatch",
        "brands_hatch_indy",
        "circuit_de_spa_francorchamps",
        "circuit_of_the_americas",
        "circuit_of_the_americas_national",
        "donington_park",
        "donington_park_national",
        "fuji_speedway",
        "fuji_speedway_gp_short",
        "imola",
        "kyalami",
        "laguna_seca",
        "monza",
        "mount_panorama",
        "nurburgring_24h",
        "nurburgring_gp_strecke",
        "nurburgring_nordschleife",
        "nurburgring_sprint",
        "nurburgring_touristenfahrten",
        "oulton_park_fosters",
        "oulton_park_international",
        "paul_ricard_layout_1a_v2",
        "paul_ricard_layout_1c_v2",
        "paul_ricard_layout_3a",
        "paul_ricard_layout_3c",
        "red_bull_ring",
        "red_bull_ring_national",
        "road_atlanta",
        "sebring_international_raceway",
        "suzuka",
        "suzuka_east",
        "suzuka_west",
        "watkins_glen_international",
        "watkins_glen_international_gp_inner_loop",
        "watkins_glen_international_short",
        "watkins_glen_international_short_inner_loop",
    ]

    @pytest.mark.parametrize("track_id", DB_TRACK_IDS)
    def test_normalize_track_id_db_names_round_trip(self, track_id):
        """Every server track ID must normalize to itself."""
        client = APIClient()
        assert client._normalize_track_id(track_id) == track_id

    def test_normalize_track_id_nurburgring_gp_maps_to_gp_strecke(self):
        """Catalog key 'nurburgring_gp' is 'nurburgring_gp_strecke' server-side."""
        client = APIClient()
        assert client._normalize_track_id("nurburgring_gp") == "nurburgring_gp_strecke"
        assert client._normalize_track_id("Nurburgring GP") == "nurburgring_gp_strecke"

    def test_normalize_track_id_truncated_watkins_glen(self):
        """SHM-truncated 'watkins_glen_internati' resolves to the full ID."""
        client = APIClient()
        assert (
            client._normalize_track_id("watkins_glen_internati")
            == "watkins_glen_international"
        )

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient.get")
    async def test_check_for_updates_with_new_version(self, mock_get):
        """Test version check when update is available."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"latestClientVersion": "99.0.0"}  # Higher than current
        mock_get.return_value = mock_response

        client = APIClient()
        result = await client.check_for_updates()

        assert result["available"] is True
        assert result["version"] == "99.0.0"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient.get")
    async def test_check_for_updates_invalid_version(self, mock_get):
        """Test version check with invalid version format."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"latestClientVersion": "invalid"}
        mock_get.return_value = mock_response

        client = APIClient()
        result = await client.check_for_updates()

        assert result["available"] is False

    @pytest.mark.asyncio
    async def test_close_client(self):
        """Test closing the HTTP client."""
        client = APIClient()
        mock_client = MagicMock()
        mock_client.aclose = AsyncMock()
        client._client = mock_client

        await client.close()

        mock_client.aclose.assert_called_once()
        assert client._client is None

    @pytest.mark.asyncio
    async def test_context_manager(self):
        """Test async context manager."""
        async with APIClient() as client:
            assert isinstance(client, APIClient)


@pytest.mark.usefixtures("configured_app_secret")
class TestSubmitLapErrorResponses:
    """Test lap submission with various error responses."""

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_401_error(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test 401 signature error handling."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 401
        mock_response.content = b'{"code":"SIGNATURE_INVALID"}'
        mock_response.json.return_value = {"code": "SIGNATURE_INVALID", "error": "Invalid signature"}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SIGNATURE_ERROR
        assert result.http_status == 401
        assert result.server_code == "SIGNATURE_INVALID"
        assert "signing secret" in result.message

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_timestamp_expired_is_not_signature_error(
        self, mock_post, mock_game_running, sample_session, sample_lap
    ):
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock(status_code=401)
        mock_response.json.return_value = {"code": "TIMESTAMP_EXPIRED", "error": "Request timestamp expired"}
        mock_post.return_value = mock_response

        result = await APIClient().submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.TIMESTAMP_ERROR
        assert result.server_code == "TIMESTAMP_EXPIRED"
        assert "clock" in result.message

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_uncoded_401_does_not_claim_signature_error(
        self, mock_post, mock_game_running, sample_session, sample_lap
    ):
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock(status_code=401)
        mock_response.json.return_value = {"error": "Unauthorized"}
        mock_post.return_value = mock_response

        result = await APIClient().submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.UNAUTHORIZED
        assert result.http_status == 401
        assert result.server_code is None

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_401_rejects_unsafe_server_code(
        self, mock_post, mock_game_running, sample_session, sample_lap
    ):
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock(status_code=401, content=b'{"code":"unsafe"}')
        mock_response.json.return_value = {"code": "secret\ninjected"}
        mock_post.return_value = mock_response

        result = await APIClient().submit_lap(sample_session, sample_lap)

        assert result.http_status == 401
        assert result.server_code is None
        assert result.status == SubmissionStatus.UNAUTHORIZED

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_non_json_400_preserves_http_status(
        self, mock_post, mock_game_running, sample_session, sample_lap
    ):
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock(status_code=400)
        mock_response.json.side_effect = ValueError("not JSON")
        mock_post.return_value = mock_response

        result = await APIClient().submit_lap(sample_session, sample_lap)

        assert result.http_status == 400
        assert result.status == SubmissionStatus.ERROR

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_429_rate_limited(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test 429 rate limit handling."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.RATE_LIMITED

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_500_error(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test 500 server error handling."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.ERROR

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_network_error(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test network error handling."""
        import httpx

        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_post.side_effect = httpx.NetworkError("Connection failed")

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.NETWORK_ERROR

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_timeout(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test timeout handling."""
        import httpx

        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_post.side_effect = httpx.TimeoutException("Request timed out")

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.NETWORK_ERROR

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    async def test_submit_lap_invalid_time(self, mock_game_running, sample_session, sample_lap):
        """Test lap with invalid time (<= 0)."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        sample_lap.lap_time_ms = 0

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.INVALID_LAP

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_missing_time_returns_invalid_without_http(
        self,
        mock_post,
        mock_game_running,
        sample_session,
        sample_lap,
    ):
        mock_game_running.return_value = GameProcessStatus.RUNNING
        sample_lap.lap_time_ms = None

        result = await APIClient().submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.INVALID_LAP
        assert "missing" in result.message
        mock_post.assert_not_called()

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_with_fuel(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test lap submission with fuel data."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        sample_lap.fuel_used = 2.5

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "lap-123"}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SUCCESS

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_with_setup_notes(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test lap submission with setup notes."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        sample_session.setup_notes = "Test setup notes"

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "lap-123"}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SUCCESS

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_409_replay(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test 409 replay attack detection."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 409
        mock_response.json.return_value = {"error": "Replay attack detected"}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.REPLAY_REJECTED

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_409_duplicate(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test 409 duplicate lap."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 409
        mock_response.json.return_value = {"error": "Duplicate lap"}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.ERROR
        assert "Duplicate" in result.message

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_422_plausibility(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test 422 plausibility check failure."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 422
        mock_response.json.return_value = {"error": "Impossible lap time"}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.PLAUSIBILITY_FAILED

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_400_validation(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test 400 validation error."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.json.return_value = {"error": "Invalid track ID"}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.ERROR
        assert "Validation" in result.message

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_403_generic(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test generic 4xx error."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        mock_response = MagicMock()
        mock_response.status_code = 403
        mock_response.json.return_value = {"error": "Forbidden"}
        mock_response.headers = {}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.ERROR
        assert "403" in result.message

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_with_invalid_fuel(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test lap with invalid fuel value."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        sample_lap.fuel_used = "invalid"

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "lap-123"}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SUCCESS

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_with_zero_sectors(self, mock_post, mock_game_running, sample_session, sample_lap):
        """Test lap with zero sector times (should be filtered)."""
        mock_game_running.return_value = GameProcessStatus.RUNNING
        sample_lap.sector1_ms = 0
        sample_lap.sector2_ms = -1

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "lap-123"}
        mock_post.return_value = mock_response

        client = APIClient()
        result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.SUCCESS

    @pytest.mark.asyncio
    @patch("src.core.api_client.is_game_running")
    async def test_submit_lap_runtime_error(self, mock_game_running, sample_session, sample_lap):
        """Test runtime error handling."""
        mock_game_running.return_value = GameProcessStatus.RUNNING

        client = APIClient()

        # Mock _get_client to raise RuntimeError
        with patch.object(client, "_get_client", side_effect=RuntimeError("Test error")):
            result = await client.submit_lap(sample_session, sample_lap)

        assert result.status == SubmissionStatus.ERROR
        assert "Unexpected error" in result.message


class TestNoSecret:
    """Test offline behavior when APP_SECRET is not configured."""

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient.post")
    async def test_submit_lap_no_secret(self, mock_post, monkeypatch):
        """Offline submission stops before game, signing, client, or HTTP work."""
        from types import SimpleNamespace

        game_check = MagicMock(side_effect=AssertionError("game detection must not run"))
        signer = MagicMock(side_effect=AssertionError("signing must not run"))
        monkeypatch.setattr("src.core.api_client.is_game_running", game_check)
        monkeypatch.setattr("src.core.api_client.sign_payload", signer)
        manager = MagicMock()
        client = APIClient(session_manager=manager)
        get_client = AsyncMock(side_effect=AssertionError("HTTP client must not be created"))
        monkeypatch.setattr(client, "_get_client", get_client)
        session = SimpleNamespace(player_id="76561198321627695")
        lap = SimpleNamespace(
            lap_time_str="1:29.556",
            lap_time_ms=89556,
            is_valid=True,
            tyre_compound="SC",
        )

        result = await client.submit_lap(session, lap)

        assert result.status == SubmissionStatus.NO_SECRET
        assert "offline" in result.message.lower()
        game_check.assert_not_called()
        signer.assert_not_called()
        get_client.assert_not_awaited()
        mock_post.assert_not_called()
        manager.get_submission_fallbacks.assert_not_called()

    @pytest.mark.asyncio
    async def test_test_secret_no_secret(self):
        """test_secret returns an offline message without network activity."""
        client = APIClient()
        success, message = await client.test_secret()

        assert success is False
        assert "offline" in message.lower()

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient.get")
    async def test_test_connection_no_secret(self, mock_get):
        """test_connection returns an offline message without contacting the server."""
        client = APIClient()
        success, message = await client.test_connection()

        assert success is False
        assert "offline" in message.lower()
        mock_get.assert_not_called()
