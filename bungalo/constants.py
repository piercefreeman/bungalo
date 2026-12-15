import os
from typing import Literal

# Port hosting our local watch server
NUT_SERVER_PORT = 3493

# Default SSH key path
DEFAULT_SSH_KEY_PATH = "~/.bungalo/id_rsa"

# Default config file path
DEFAULT_CONFIG_FILE = "~/.bungalo/config.toml"

# Default rclone config file path
DEFAULT_RCLONE_CONFIG_FILE = "~/.bungalo/rclone.conf"

# Default media ingest state path
DEFAULT_MEDIA_INGEST_STATE_FILE = "~/.bungalo/media_ingest/state.json"

# Default pyicloud cookie path
DEFAULT_PYICLOUD_COOKIE_PATH = "~/.bungalo/pyicloud"

if os.environ.get("BUNGALO_ROLE") == "worker":
    DEFAULT_MEDIA_INGEST_STATE_FILE = "/state/media_ingest/state.json"
    DEFAULT_PYICLOUD_COOKIE_PATH = "/state/pyicloud"

Role = Literal["web", "ups", "worker", "power"]
