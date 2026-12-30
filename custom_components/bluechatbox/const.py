"""Constants for BlueChatBox."""

DOMAIN = "bluechatbox"
VERSION = "0.1.0"
PLUGIN = "homeassistant-bluechatbox"

CONF_OWNER = "owner"
CONF_TRUSTED = "trusted"
CONF_ALWAYS_ASK = "always_ask"

EVENT_BUTTON = "bluechatbox_button"
SIGNAL_GROUPS = "bluechatbox_groups"
SIGNAL_STATUS = "bluechatbox_status"

MAX_FILE_BYTES = 10 * 1024 * 1024
CONFIRM_SECONDS = 5 * 60
BUTTON_SECONDS = 24 * 3600
REQUEST_SECONDS = 65 * 60
LATE_SECONDS = 10 * 60  # a command older than this isn't carried out: Home Assistant was off when it was sent
