"""What makes this server the Windows server. Everything else is in ../server-core."""

NAME = "server-windows"
BOARD = "server PC"            # shown in the dashboard
BOARD_SHORT = "PC"
HAS_COIN_SLOT = False          # no GPIO: the cashier adds time (Traditional Café Mode)

# Never used here; config.py needs the names to exist.
COIN_PIN = 0
RELAY_PIN = 0
MAX_PIN = 0
PIN_HELP = ""


def load_gpio():
    raise ImportError("no GPIO on Windows")


def gpio_channel(pin):
    return pin
