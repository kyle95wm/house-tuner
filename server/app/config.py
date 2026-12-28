"""Server settings, read from environment variables (see .env.example)."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict



class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    data_dir: Path = Path("/data")
    port: int = 8787
    admin_password: str = ""
    # gluetun's HTTP proxy (e.g. http://gluetun:8888). Empty: no VPN available.
    vpn_proxy: str = ""
    # gluetun's control server, for the VPN status on the admin page.
    vpn_control: str = "http://gluetun:8000"
    # gluetun's server list, shared read-only through the vpn-data volume.
    vpn_servers_file: str = "/vpn/servers.json"
    # A second VPN (gluetun2), for sources that need another country. Empty: none.
    vpn2_proxy: str = ""
    vpn2_control: str = "http://gluetun2:8000"
    # "primary" (the main server) or "standby" (the backup on another Mac; see standby.py).
    role: str = "primary"
    # On the backup: the main server's address, to check whether it's up.
    primary_url: str = ""
    # On the main server: the backup's address, for its status on the Settings page.
    standby_url: str = ""
    # Where to fetch app updates: a GitHub repository ("owner/name") whose releases carry the
    # APK. Empty: only APKs published straight into DATA_DIR/releases (build-apk.sh --publish).
    app_releases_repo: str = ""
    # TheSportsDB's key, for the sports calendar (see fixtures.py). Empty: never contacted.
    sportsdb_key: str = ""
    # Where recordings go (streams/recorder.py). Empty: this server doesn't record.
    recordings_dir: str = ""
    # Gigabytes always left free on that disk: a recording ends rather than go below it.
    recordings_keep_free_gb: int = 100
    # Where finished ones are moved to: rclone's remote control, and the folder as rclone
    # names it (see nas.py). Empty: they stay in recordings_dir.
    nas_url: str = ""
    nas_path: str = ""
    # The demo (demo/start.sh): made-up channels and TVs. The admin pages say so, and the
    # sign-in page gives the demo's logins.
    demo: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
