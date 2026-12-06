import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.backend.bridge import BridgeController
from app.backend.mqtt_service import MqttHandler
from app.backend.sector_client import RateLimitedError
from app.backend.security import SecretCipher
from app.backend.storage import ConfigManager, StateManager, format_rate_limit


def _make_config(tmp_path: Path) -> ConfigManager:
    cfg_path = tmp_path / "user_config.yaml"
    cipher = SecretCipher(key_path=tmp_path / "secrets.key")
    cfg = ConfigManager(cfg_path, cipher=cipher)
    cfg.data.update(
        {
            "email": "user@example.com",
            "password": "pw",
            "panel_id": "999",
            "panel_code": "1234",
            "mqtt_broker": "127.0.0.1",
            "mqtt_port": 1883,
            "mqtt_prefix": "sector",
            "discovery_prefix": "homeassistant",
            "poll_interval": 60,
        }
    )
    cfg.save()
    return cfg


def test_mqtt_sets_lwt_before_connect_async(tmp_path: Path):
    # Regression test for B7: will_set() must be called BEFORE connect_async()
    cfg = _make_config(tmp_path)
    handler = MqttHandler(cfg)

    call_order: list[str] = []
    fake_client = MagicMock()
    fake_client.will_set.side_effect = lambda *a, **kw: call_order.append("will_set")
    fake_client.connect_async.side_effect = lambda *a, **kw: call_order.append("connect_async")
    fake_client.loop_start.side_effect = lambda *a, **kw: call_order.append("loop_start")

    handler._create_client = MagicMock(return_value=fake_client)  # type: ignore[method-assign]
    handler.start()

    assert call_order == ["will_set", "connect_async", "loop_start"]


def test_mqtt_publishes_combined_sensor_state_without_overwrite(tmp_path: Path):
    # Regression test for B3: temperature, humidity, and battery share one state payload
    cfg = _make_config(tmp_path)
    handler = MqttHandler(cfg)
    handler.client = MagicMock()

    handler.publish_sensors(
        [
            {
                "serial": "11:22",
                "name": "Living Room",
                "temperature": 22.1,
                "humidity": 44,
                "low_battery": False,
            }
        ]
    )

    state_publishes = [
        call for call in handler.client.publish.call_args_list if call.args[0] == "sector/sensor/1122/state"
    ]
    assert len(state_publishes) == 1
    payload = json.loads(state_publishes[0].args[1])
    assert payload == {"temperature": 22.1, "humidity": 44, "low_battery": False}


def test_mqtt_ignores_other_panel_id_commands(tmp_path: Path):
    cfg = _make_config(tmp_path)
    arm_cb = AsyncMock()
    handler = MqttHandler(cfg, on_arm_command=arm_cb)

    wrong_msg = MagicMock()
    wrong_msg.topic = "sector/OTHER_PANEL/set"
    wrong_msg.payload = b"ARM_AWAY"
    handler.on_message(handler.client, None, wrong_msg)
    arm_cb.assert_not_called()


@pytest.mark.asyncio
async def test_bridge_short_circuits_on_rate_limit_and_saves_next_retry(tmp_path: Path):
    # Regression test for B4 & B6:
    # 1. RateLimitedError on get_logs skips get_temperatures/get_humidity and preserves cached sensors.
    # 2. next_retry is persisted to state.json BEFORE sleeping.
    cfg = _make_config(tmp_path)
    state_file = tmp_path / "state.json"
    state_mgr = StateManager(state_file)
    state_mgr.data["latest_data"]["sensors"] = [{"serial": "S1", "name": "Hall", "temperature": 20.0}]
    state_mgr.save()

    mqtt = MagicMock(spec=MqttHandler)
    bridge = BridgeController(cfg, state_mgr, mqtt)

    fake_api = MagicMock()
    fake_api.access_token = "valid-token"
    fake_api.get_logs = AsyncMock(side_effect=RateLimitedError())
    fake_api.get_temperatures = AsyncMock()
    fake_api.get_humidity = AsyncMock()
    fake_api.close = AsyncMock()
    bridge.sector_api = fake_api

    async def stop_after_first_sleep(timeout_s):
        bridge._running = False

    bridge._wait_or_wakeup = AsyncMock(side_effect=stop_after_first_sleep)  # type: ignore[method-assign]
    bridge._running = True
    await bridge.poll_loop()

    fake_api.get_temperatures.assert_not_awaited()
    fake_api.get_humidity.assert_not_awaited()
    assert bridge.latest_data["sensors"] == [{"serial": "S1", "name": "Hall", "temperature": 20.0}]

    # Verify next_retry was persisted to disk
    reloaded = StateManager(state_file)
    assert isinstance(reloaded.data["latest_data"]["next_retry"], int)
    assert reloaded.data["latest_data"]["next_retry"] > 0


def test_mqtt_publishes_changed_by_attributes_and_last_user(tmp_path: Path):
    cfg = _make_config(tmp_path)
    handler = MqttHandler(cfg)
    handler.client = MagicMock()

    handler.publish_discovery(force=True)
    disc_topics = [call.args[0] for call in handler.client.publish.call_args_list]
    assert "homeassistant/sensor/sa_999_last_user/config" in disc_topics

    handler.client.publish.reset_mock()
    handler.publish_state("armed", changed_by="Alice", channel="Tag", event_time="08:30")

    published = {call.args[0]: call.args[1] for call in handler.client.publish.call_args_list}
    assert published["sector/999/state"] == "armed_away"
    assert published["sector/999/last_user"] == "Alice"
    attrs = json.loads(published["sector/999/attributes"])
    assert attrs == {
        "changed_by": "Alice",
        "channel": "Tag",
        "event_time": "08:30",
        "raw_state": "armed",
    }


@pytest.mark.asyncio
async def test_bridge_tiered_polling_skips_sensors_until_interval_or_force(tmp_path: Path):
    cfg = _make_config(tmp_path)
    cfg.data["poll_interval"] = 20
    cfg.data["sensor_poll_interval"] = 600
    cfg.save()

    state_mgr = StateManager(tmp_path / "state.json")
    mqtt = MagicMock(spec=MqttHandler)
    bridge = BridgeController(cfg, state_mgr, mqtt)

    fake_api = MagicMock()
    fake_api.access_token = "valid-token"
    fake_api.consume_request_count = MagicMock(return_value=1)
    fake_api.reset_endpoint_cache = MagicMock()
    fake_api.get_logs = AsyncMock(
        return_value=[{"EventType": "armed", "User": "Daniel", "Channel": "App", "Time": "10:15"}]
    )
    fake_api.get_temperatures = AsyncMock(
        return_value=[{"SerialNo": "S1", "Label": "Kitchen", "Temperature": 21.0}]
    )
    fake_api.get_humidity = AsyncMock(return_value=[])
    bridge.sector_api = fake_api

    # Poll #1 (initial): polls BOTH logs and sensors
    res1 = await bridge._run_single_poll()
    assert res1 == "CONNECTED"
    assert bridge.latest_data["changed_by"] == "Daniel"
    assert bridge.latest_data["changed_channel"] == "App"
    assert fake_api.get_logs.await_count == 1
    assert fake_api.get_temperatures.await_count == 1

    # Poll #2 (immediately after, <600s elapsed): polls ONLY logs (skips sensors)
    res2 = await bridge._run_single_poll()
    assert res2 == "CONNECTED"
    assert fake_api.get_logs.await_count == 2
    assert fake_api.get_temperatures.await_count == 1

    # Poll #3 (Force Update requested): refreshes both logs AND sensors immediately
    bridge.request_force_update()
    res3 = await bridge._run_single_poll()
    assert res3 == "CONNECTED"
    assert fake_api.get_logs.await_count == 3
    assert fake_api.get_temperatures.await_count == 2


@pytest.mark.asyncio
async def test_bridge_tracks_lower_bound_and_exact_hourly_daily_limits_with_reset(tmp_path: Path):
    cfg = _make_config(tmp_path)
    cfg.data["sensor_poll_interval"] = 0
    cfg.save()

    state_file = tmp_path / "state.json"
    state_mgr = StateManager(state_file)
    mqtt = MagicMock(spec=MqttHandler)
    bridge = BridgeController(cfg, state_mgr, mqtt)

    fake_api = MagicMock()
    fake_api.access_token = "valid-token"
    fake_api.reset_endpoint_cache = MagicMock()
    bridge.sector_api = fake_api

    # 1. Running 72 calls without hitting rate limit proves limit is >72 (not '?')
    fake_api.get_logs = AsyncMock(return_value=[{"EventType": "disarmed"}])
    fake_api.consume_request_count = MagicMock(side_effect=[0, 72])
    assert await bridge._run_single_poll() == "CONNECTED"
    assert state_mgr.data["polls_hour"] == 72
    assert format_rate_limit(state_mgr.data["known_limit_hour"], state_mgr.data["max_safe_hour"]) == ">72"
    assert format_rate_limit(state_mgr.data["known_limit_day"], state_mgr.data["max_safe_day"]) == ">72"

    # 2. Hitting HTTP 429 at 75 calls locks in exact hourly limit '75', while daily stays '>75'
    fake_api.get_logs = AsyncMock(side_effect=RateLimitedError())
    fake_api.consume_request_count = MagicMock(side_effect=[0, 3])
    bridge.system_state = await bridge._run_single_poll()
    assert bridge.system_state == "RATE_LIMITED"
    assert format_rate_limit(state_mgr.data["known_limit_hour"], state_mgr.data["max_safe_hour"]) == "75"
    assert format_rate_limit(state_mgr.data["known_limit_day"], state_mgr.data["max_safe_day"]) == ">75"

    # 3. Later partial hour hitting HTTP 429 at 15 calls MUST NOT overwrite 75 down to 15
    state_mgr.data["polls_hour"] = 0
    bridge.system_state = "CONNECTED"
    fake_api.consume_request_count = MagicMock(side_effect=[0, 15])
    bridge.system_state = await bridge._run_single_poll()
    assert bridge.system_state == "RATE_LIMITED"
    assert format_rate_limit(state_mgr.data["known_limit_hour"], state_mgr.data["max_safe_hour"]) == "75"
    assert format_rate_limit(state_mgr.data["known_limit_day"], state_mgr.data["max_safe_day"]) == ">90"

    # 4. Still getting 429 at the start of a fresh clock hour (polls_hour == 0) records daily limit '90'
    state_mgr.data["current_hour"] = "2000-01-01 00"
    bridge.system_state = "CONNECTED"
    fake_api.consume_request_count = MagicMock(side_effect=[0, 0])
    bridge.system_state = await bridge._run_single_poll()
    assert state_mgr.data["polls_hour"] == 0
    assert format_rate_limit(state_mgr.data["known_limit_day"], state_mgr.data["max_safe_day"]) == "90"

    # 5. Resetting clears both hourly and daily back to '?'
    bridge.reset_rate_limit()
    reloaded = StateManager(state_file)
    assert format_rate_limit(reloaded.data["known_limit_hour"], reloaded.data["max_safe_hour"]) == "?"
    assert format_rate_limit(reloaded.data["known_limit_day"], reloaded.data["max_safe_day"]) == "?"

    # 6. If 15 was recorded as an exact limit and a clean hour surpasses it (64), it becomes '>64'
    state_mgr.data["polls_hour"] = 0
    bridge.system_state = "CONNECTED"
    fake_api.consume_request_count = MagicMock(side_effect=[0, 15])
    bridge.system_state = await bridge._run_single_poll()
    assert format_rate_limit(state_mgr.data["known_limit_hour"], state_mgr.data["max_safe_hour"]) == "15"

    state_mgr.data["polls_hour"] = 0
    fake_api.get_logs = AsyncMock(return_value=[{"EventType": "disarmed"}])
    fake_api.consume_request_count = MagicMock(side_effect=[0, 64])
    bridge.system_state = await bridge._run_single_poll()
    assert bridge.system_state == "CONNECTED"
    assert format_rate_limit(state_mgr.data["known_limit_hour"], state_mgr.data["max_safe_hour"]) == ">64"
