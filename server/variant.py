"""What makes this server a Raspberry Pi server. Everything else is in ../server-core."""

NAME = "server"
BOARD = "Raspberry Pi"         # shown in the dashboard
BOARD_SHORT = "Pi"
HAS_COIN_SLOT = True           # GPIO coin acceptor + relay

# BCM numbers. BCM 4 = pin 7 (coin signal), BCM 6 = pin 31 (relay).
COIN_PIN = 4
RELAY_PIN = 6
MAX_PIN = 27
PIN_HELP = "Use BCM numbers, 0–27 (run <code>pinout</code> on the Raspberry Pi to see them)."


def load_gpio():
    """The board's GPIO module, already in the right numbering mode.
    rpi-lgpio provides RPi.GPIO on every model, including the Pi 5."""
    import RPi.GPIO as GPIO
    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.BCM)
    return GPIO


def gpio_channel(pin):
    return int(pin)
