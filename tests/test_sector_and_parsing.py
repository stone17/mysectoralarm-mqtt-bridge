from unittest.mock import AsyncMock, patch

import pytest

from app.backend.bridge import extract_alarm_details, extract_alarm_status, parse_sensors
from app.backend.logging_handler import memory_handler
from app.backend.sector_client import RateLimitedError, SectorAlarmAPI, UnauthorizedError


def test_extract_alarm_status_handles_case_and_non_alarm_events():
    # Regression test for B5: non-alarm log event ("lock") while armed must NOT report "disarmed"
    logs = [
        {"EventType": "lock", "Time": "12:05"},
        {"EventType": "Armed", "Time": "12:00"},
    ]
    assert extract_alarm_status(logs, fallback="Unknown") == "armed"

    assert extract_alarm_status([{"EventType": "PartialArmed"}]) == "partialarmed"
    assert extract_alarm_status([{"EventType": "Disarmed"}]) == "disarmed"

    # Fallback to GetPanelStatus when logs contain no arm/disarm events
    assert extract_alarm_status([{"EventType": "plug_on"}], panel_status={"Status": 3}) == "armed"
    assert extract_alarm_status([], panel_status={"Status": 2}) == "partialarmed"
    assert extract_alarm_status([], panel_status={"Status": 1}) == "disarmed"


def test_extract_alarm_details_returns_who_channel_and_time():
    logs = [
        {"EventType": "lock", "User": "SmartLock", "Time": "18:10"},
        {"EventType": "disarmed", "User": "Daniel", "Channel": "App", "Time": "Today 18:05"},
    ]
    details = extract_alarm_details(logs)
    assert details == {
        "status": "disarmed",
        "changed_by": "Daniel",
        "channel": "App",
        "event_time": "Today 18:05",
    }


def test_parse_sensors_merges_temp_humidity_and_battery():
    temps = {
        "Sections": [
            {
                "Places": [
                    {
                        "Components": [
                            {"SerialNo": "AA:BB", "Label": "Kid's Room", "Temperature": 21.4, "LowBattery": True}
                        ]
                    }
                ]
            }
        ]
    }
    hums = [{"SerialNo": "AA:BB", "Label": "Kid's Room", "Humidity": 48}]

    sensors = parse_sensors(temps, hums)
    assert len(sensors) == 1
    assert sensors[0]["serial"] == "AA:BB"
    assert sensors[0]["name"] == "Kid's Room"
    assert sensors[0]["temperature"] == 21.4
    assert sensors[0]["humidity"] == 48
    assert sensors[0]["low_battery"] is True


@pytest.mark.asyncio
async def test_login_propagates_rate_limit_from_token_validation():
    # Regression test for B6: 429 during validate_token must NOT return "SUCCESS"
    api = SectorAlarmAPI("user@example.com", "secret", "12345", token="existing-token")
    with patch.object(api, "validate_token", new=AsyncMock(return_value="RATE_LIMITED")):
        res = await api.login(force=False)
    assert res == "RATE_LIMITED"
    await api.close()


@pytest.mark.asyncio
async def test_sensor_empty_list_does_not_trigger_v1_fallback():
    # Regression test for B6: empty list [] is valid and must not fire a second HTTP request
    api = SectorAlarmAPI("user@example.com", "secret", "12345", token="tok")
    mock_req = AsyncMock(return_value=([], 200))
    with patch.object(api, "_request", new=mock_req):
        temps = await api.get_temperatures()
    assert temps == []
    assert mock_req.await_count == 1
    await api.close()


@pytest.mark.asyncio
async def test_humidity_404_caches_unsupported_flag():
    api = SectorAlarmAPI("user@example.com", "secret", "12345", token="tok")
    mock_req = AsyncMock(side_effect=[(None, 404), (None, 404)])
    with patch.object(api, "_request", new=mock_req):
        first = await api.get_humidity()
        second = await api.get_humidity()
    assert first == []
    assert second == []
    assert mock_req.await_count == 2  # Second call skipped HTTP completely
    await api.close()


@pytest.mark.asyncio
async def test_validate_2fa_never_logs_verification_code():
    memory_handler.logs.clear()
    api = SectorAlarmAPI("user@example.com", "secret", "12345")

    class FakeResp:
        status = 200

        async def json(self, content_type=None):
            return {"AuthorizationToken": "tok-xyz"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        closed = False

        def post(self, *args, **kwargs):
            return FakeResp()

        async def close(self):
            pass

    api.session = FakeSession()  # type: ignore[assignment]
    ok = await api.validate_2fa(" 654321 ")
    assert ok is True
    assert api.access_token == "tok-xyz"
    joined_logs = "\n".join(memory_handler.logs)
    assert "654321" not in joined_logs
    assert "tok-xyz" not in joined_logs


@pytest.mark.asyncio
async def test_request_counter_excludes_429_responses():
    api = SectorAlarmAPI("user@example.com", "secret", "12345", token="tok")

    class FakeResp:
        def __init__(self, status: int, body: str = "[]"):
            self.status = status
            self._body = body

        async def text(self):
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    responses = [FakeResp(200, "[]"), FakeResp(200, "[]"), FakeResp(429, "")]

    class FakeSession:
        closed = False

        def request(self, *args, **kwargs):
            return responses.pop(0)

        async def close(self):
            pass

    api.session = FakeSession()  # type: ignore[assignment]
    assert await api.get_logs() == []
    assert await api.get_logs() == []
    with pytest.raises(RateLimitedError):
        await api.get_logs()

    # Only the 2 accepted calls should be counted; the 429 rejection itself is excluded
    assert api.consume_request_count() == 2
    assert api.consume_request_count() == 0
    await api.close()
