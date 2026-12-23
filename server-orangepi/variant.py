"""What makes this server an Orange Pi server. Everything else is in ../server-core."""

NAME = "server-orangepi"
BOARD = "Orange Pi"            # shown in the dashboard
BOARD_SHORT = "OPi"
HAS_COIN_SLOT = True           # GPIO coin acceptor + relay

# GPIO numbers are Allwinner SUNXI numbers (PA0=0 ... PA12=12, PB0=32, PC0=64),
# the same ones `gpio readall` prints. Orange Pi One: PA12 = pin 3, PA11 = pin 5.
COIN_PIN = 12
RELAY_PIN = 11
MAX_PIN = 255
PIN_HELP = "Use SUNXI numbers (run <code>gpio readall</code> on the Orange Pi to see them)."


def load_gpio():
    """The board's GPIO module, already in the right numbering mode."""
    import OPi.GPIO as GPIO
    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.SUNXI)   # port names; independent of the header revision
    return GPIO


def gpio_channel(pin):
    """SUNXI number -> the port name OPi.GPIO wants, e.g. 12 -> 'PA12'."""
    if isinstance(pin, str):
        return pin.strip().upper()
    bank, offset = divmod(int(pin), 32)
    return f"P{chr(ord('A') + bank)}{offset}"
