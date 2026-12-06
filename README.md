# Sector Alarm MQTT Bridge

A standalone bridge that connects your **Sector Alarm** system to **MQTT**, designed for seamless integration with **Home Assistant** and other smart home platforms.

It includes a responsive **Web Dashboard** for configuration, live status monitoring, log inspection, and handling Two-Factor Authentication (2FA) challenges without restarting the container.

## ✨ Features

* **Real-time Status, User Attribution & Sensors**: Polls alarm state, **who armed/disarmed the house** (`User` + `Channel` such as App, Keypad, or Tag), temperature, humidity, and sensor battery status.
* **Configurable Tiered Polling**: Separate fast **Alarm Status Interval** (1 API call, e.g. every `20–30s`) and slower **Sensor Polling Interval** (e.g. every `600s` / 10 min, or `0` to disable), with a live hourly API call estimator in Settings.
* **MQTT Auto-Discovery**: Automatically registers Home Assistant entities for the Alarm Control Panel (including `changed_by` attributes), Last User sensor, Toggle Switch, Force Update button, Temperature/Humidity sensors, and Low Battery binary sensors.
* **Responsive Web Dashboard**: Lean sidebar layout optimized for both desktop and mobile phones, featuring live DOM updates, **Live Logs**, **Raw API Data** inspection, and persistent dismissible error notifications.
* **Resilient Rate Limiting**: Handles Sector Alarm HTTP 429 rate limits (`wait_next_hour` or `exponential_backoff`), tracks both safe lower-bound (`>n`) and exact (`N`) hourly/daily rate limits (resettable in Settings), and persists `next_retry` across container restarts.
* **Manual Overrides**: Force-publish the alarm state to MQTT from the Web UI while rate-limited or offline.
* **Encrypted Credential Storage**: Encrypts passwords, Panel PIN codes, and bearer tokens at rest using Fernet (`secrets.key`) and masks them in the UI.
* **2FA Support**: Handles SMS/email verification codes directly in the Web UI, pausing background polls cleanly while waiting for input.

## 🚀 Quick Start

### 1. Docker Compose
Create a `docker-compose.yaml` file:

```yaml
services:
  sector-bridge:
    build: .
    container_name: sector-bridge
    restart: unless-stopped
    network_mode: host  # Recommended for local MQTT brokers
    volumes:
      - ./config:/config
    environment:
      - TZ=Europe/Stockholm
      - MQTT_BROKER=192.168.0.100
      - MQTT_PORT=1883
      - CONFIG_PATH=/config/sector_config.yaml
```

> **Configuration file compatibility**: Both `sector_config.yaml` and `user_config.yaml` are supported automatically. Existing `/config/sector_config.yaml` and `/config/secrets.key` volumes upgrade in place without losing credentials.

### 2. Run the Container
```bash
docker compose up -d --build
```

### 3. Configure
Open your browser and navigate to `http://<YOUR_IP>:8000`.
1. Open **⚙️ Settings** in the left navigation panel.
2. Enter your MQTT Broker details.
3. Enter your Sector Alarm email, password, Panel ID, and optional Panel PIN code.
4. Click **Save Settings** (changes apply immediately without restarting the container).

## 🔐 Two-Factor Authentication (2FA)
1. **Automatic Trigger**: When Sector Alarm requires verification, the bridge enters `WAITING_2FA`, pauses background polling, and sends an SMS/email code.
2. **Enter Code**: Submit the 6-digit code in the Dashboard banner.
3. **Resume**: The bridge encrypts and stores the authorization token and resumes polling immediately.

If you need to force a new login/SMS challenge, use the **Trigger 2FA SMS** button in Settings or on the error banner.

## 📡 MQTT Topics

| Topic | Payload | Description |
| :--- | :--- | :--- |
| `sector/<panel_id>/state` | `armed_away`, `armed_home`, `disarmed` | Current alarm state |
| `sector/<panel_id>/set` | `ARM_AWAY`, `ARM_HOME`, `DISARM` | Command to change alarm state |
| `sector/<panel_id>/last_user` | `Daniel`, `Unknown` | User who last armed/disarmed the panel |
| `sector/<panel_id>/attributes` | `{"changed_by": "Daniel", "channel": "App", "event_time": "..."}` | Panel event metadata (`json_attributes_topic`) |
| `sector/<panel_id>/state_switch` | `ON`, `OFF` | Simple switch state |
| `sector/<panel_id>/set_switch` | `ON`, `OFF` | Simple switch command (`ON`=Arm Away, `OFF`=Disarm) |
| `sector/sensor/<serial>/state` | `{"temperature": 21.5, "humidity": 45, "low_battery": false}` | Combined sensor telemetry |
| `sector/bridge/force_update` | `UPDATE` | Command to schedule an immediate poll |
| `sector/bridge/status` | `online`, `offline` | Bridge MQTT availability (LWT backed) |

## 🛠️ Local Development & Testing

```bash
# Install runtime + test dependencies
pip install -r requirements-dev.txt

# Run automated unit & regression tests with coverage
pytest --cov=app

# Run server locally (stores config in ./config/user_config.yaml if /config is not writable)
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

## 📄 License
MIT License
