import asyncio
import json

from app.backend.storage import ConfigManager, resolve_config_path
from app.sector import SectorAlarmAPI


async def main() -> None:
    config_path = resolve_config_path()
    print(f"Loading configuration from: {config_path}")
    cfg = ConfigManager(config_path)

    if not cfg.data.get("email") or not cfg.data.get("panel_id"):
        print("No email or panel_id configured. Save credentials via the Web UI or config YAML first.")
        return

    api = SectorAlarmAPI(
        cfg.data["email"],
        cfg.data["password"],
        cfg.data["panel_id"],
        cfg.data.get("token") or None,
    )

    try:
        print("Logging in...")
        login_result = await api.login(force=False)
        print(f"Login result: {login_result}")

        if login_result == "SUCCESS":
            print("\n--- GET LOGS ---")
            try:
                logs = await api.get_logs()
                dumped = json.dumps(logs, indent=2)
                print(dumped[:1000] + ("..." if len(dumped) > 1000 else ""))
            except Exception as exc:
                print(f"Error getting logs: {exc}")

            print("\n--- GET TEMPERATURES ---")
            try:
                temps = await api.get_temperatures()
                dumped = json.dumps(temps, indent=2)
                print(dumped[:1000] + ("..." if len(dumped) > 1000 else ""))
            except Exception as exc:
                print(f"Error getting temperatures: {exc}")

            print("\n--- GET HUMIDITY ---")
            try:
                hums = await api.get_humidity()
                dumped = json.dumps(hums, indent=2)
                print(dumped[:1000] + ("..." if len(dumped) > 1000 else ""))
            except Exception as exc:
                print(f"Error getting humidity: {exc}")
    finally:
        await api.close()


if __name__ == "__main__":
    asyncio.run(main())
