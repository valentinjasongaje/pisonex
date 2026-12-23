import queue
import threading
import time
import logging

import variant
from config import settings

logger = logging.getLogger(__name__)


class CoinSlot:
    """
    Detects coin pulses from a UCB Mini v4 coin acceptor.

    The UCB Mini v4 outputs 5V active-HIGH pulses (normally LOW).
    Each denomination sends N pulses: ₱1 = 1 pulse, ₱5 = 5 pulses, ₱10 = 10 pulses.
    Pulses are batched: once COIN_PULSE_TIMEOUT seconds pass without a new pulse,
    the batch is finalised and on_coin_complete is called with the total peso amount.

    Detection uses a 1 ms polling thread instead of GPIO sysfs interrupts.
    This avoids the "Failed to add edge detection" RuntimeError that occurs when
    a pin has a stuck kernel interrupt from a previous run.

    Wiring: docs/wiring.md (pins and voltage divider for both boards). The relay
    switches the acceptor's 12 V line: HIGH = acceptor powered.
    """

    def __init__(self, on_coin_complete, on_coin_progress=None):
        """
        on_coin_complete: callable(amount_pesos: int)
            Called when a full coin insertion is detected.
        on_coin_progress: callable(pesos_so_far: int) | None
            Called on each debounced pulse so the UI can show a running total.
        """
        self._on_complete = on_coin_complete
        self._on_progress = on_coin_progress
        self._pulse_count = 0
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._last_pulse_time = 0.0
        self._enabled = False
        self._relay_ok = False          # True only if relay pin configured OK
        # This slot's own pins, fixed in _setup_gpio: `settings` already holds the
        # NEW pins while an old slot is shut down after a change in the dashboard.
        self._coin_ch = None               # e.g. "PA12" (Orange Pi) or 4 (Raspberry Pi)
        self._relay_ch = None
        self._detect_edge = "FALLING"   # overwritten in _setup_gpio
        self._stop_polling: threading.Event | None = None
        self._poll_thread: threading.Thread | None = None

        # Progress display queue — keeps the poller unblocked while LCD writes
        self._progress_queue: queue.SimpleQueue = queue.SimpleQueue()
        if on_coin_progress:
            self._progress_thread = threading.Thread(
                target=self._progress_worker,
                name="coin-progress",
                daemon=True,
            )
            self._progress_thread.start()

        self._setup_gpio()

    def _setup_gpio(self):
        try:
            GPIO = self._GPIO = variant.load_gpio()
        except ImportError as e:
            self._GPIO = None
            logger.warning("CoinSlot: GPIO library not available (%s) — running in simulation mode", e)
            return

        self._coin_ch = variant.gpio_channel(settings.COIN_PIN)
        self._relay_ch = variant.gpio_channel(settings.RELAY_PIN)

        # ── Relay pin ────────────────────────────────────────────────────────
        try:
            GPIO.setup(self._relay_ch, GPIO.OUT, initial=GPIO.LOW)
            self._relay_ok = True
            logger.info("CoinSlot: relay pin %s ready — starts LOW (unpowered)",
                        self._relay_ch)
        except Exception as e:
            logger.error("CoinSlot: relay pin %s setup FAILED: %s — relay will not work. "
                         "Set a valid RELAY_PIN from Settings → Coin Slot Hardware.",
                         self._relay_ch, e)

        # ── Coin signal pin (polling — no sysfs interrupt) ───────────────────
        # FALLING + PUD_UP  → custom board with optocoupler (active-LOW pulse)
        # RISING  + PUD_DOWN → direct / buffered signal     (active-HIGH pulse)
        edge_name = settings.COIN_EDGE.upper()
        if edge_name == "FALLING":
            pull, pull_name = GPIO.PUD_UP, "PUD_UP"
        else:
            pull, pull_name = GPIO.PUD_DOWN, "PUD_DOWN"

        self._detect_edge = edge_name

        try:
            GPIO.setup(self._coin_ch, GPIO.IN, pull_up_down=pull)
            logger.info("CoinSlot: coin pin %s ready (%s, %s) — polling mode",
                        self._coin_ch, pull_name, edge_name)

            self._stop_polling = threading.Event()
            self._poll_thread = threading.Thread(
                target=self._poll_loop,
                name="coin-poller",
                daemon=True,
            )
            self._poll_thread.start()

        except Exception as e:
            logger.error("CoinSlot: coin pin %s setup FAILED: %s — coin detection will not work",
                         self._coin_ch, e)

    # ── Polling thread ────────────────────────────────────────────────────────

    def _poll_loop(self):
        """
        Polls the coin pin every 1 ms and fires _pulse_detected on each
        matching edge transition.  1 ms is fast enough to catch the UCB Mini
        v4's ~50 ms pulses while adding negligible CPU load on the Pi.
        """
        GPIO = self._GPIO
        last_level = GPIO.input(self._coin_ch)

        while not self._stop_polling.is_set():
            level = GPIO.input(self._coin_ch)

            if level != last_level:
                is_match = (
                    (self._detect_edge == "FALLING" and level == 0) or
                    (self._detect_edge == "RISING"  and level == 1)
                )
                if is_match:
                    self._pulse_detected(self._coin_ch)
                last_level = level

            time.sleep(0.001)   # 1 ms poll interval

    # ── Enable / disable relay ────────────────────────────────────────────────

    def enable(self):
        """Power the coin acceptor via relay and enable pulse detection."""
        if self._GPIO and self._relay_ok:
            self._GPIO.output(self._relay_ch, self._GPIO.HIGH)
            logger.info("CoinSlot: relay %s → HIGH (coin acceptor powered)",
                        self._relay_ch)
        self._enabled = True

    def disable(self):
        """Cut power to coin acceptor via relay and clear any pending pulses."""
        self._enabled = False
        if self._GPIO and self._relay_ok:
            self._GPIO.output(self._relay_ch, self._GPIO.LOW)
            logger.info("CoinSlot: relay %s → LOW (coin acceptor unpowered)",
                        self._relay_ch)
        with self._lock:
            self._pulse_count = 0
            if self._timer:
                self._timer.cancel()
                self._timer = None

    # ── Simulation ────────────────────────────────────────────────────────────

    def simulate_coin(self, pesos: int):
        """Simulate a coin insertion — for development/testing only."""
        logger.info("CoinSlot: simulating ₱%d", pesos)
        self._on_complete(pesos)

    # ── Pulse handling ────────────────────────────────────────────────────────

    def _pulse_detected(self, _channel):
        if not self._enabled:
            return

        now = time.monotonic()
        current_count = None
        with self._lock:
            # Software debounce — ignore transitions closer together than COIN_DEBOUNCE_MS
            if now - self._last_pulse_time < (settings.COIN_DEBOUNCE_MS / 1000):
                return
            self._last_pulse_time = now
            self._pulse_count += 1
            current_count = self._pulse_count
            logger.debug("CoinSlot: pulse #%d", self._pulse_count)

            if self._timer:
                self._timer.cancel()
            self._timer = threading.Timer(
                settings.COIN_PULSE_TIMEOUT,
                self._finalize,
            )
            self._timer.daemon = True
            self._timer.start()

        if self._on_progress:
            self._progress_queue.put(current_count)

    def _progress_worker(self):
        """
        Dedicated thread that drains the progress queue and calls _on_progress
        with only the latest value.  Keeps the polling thread unblocked while
        the LCD does slow I2C writes.
        """
        while True:
            pesos = self._progress_queue.get()   # blocks until a value arrives
            if pesos is None:                    # sentinel from cleanup()
                return
            # Drain the queue — if more pulses arrived while LCD was writing,
            # skip stale values and only display the latest count.
            while True:
                try:
                    latest = self._progress_queue.get_nowait()
                    if latest is None:
                        return
                    pesos = latest
                except queue.Empty:
                    break
            self._on_progress(pesos)

    def _finalize(self):
        with self._lock:
            amount = self._pulse_count
            self._pulse_count = 0
            self._timer = None

        if amount > 0:
            logger.info("CoinSlot: finalized ₱%d", amount)
            self._on_complete(amount)

    def flush_pending(self):
        """Finalize any pulses counted so far immediately.

        Used when the client presses 'Done inserting Coins' so coins still
        being counted in the current batch are credited and not lost. Safe to
        call with an empty batch — _finalize is a no-op when no pulses pending.
        """
        if self._timer:
            self._timer.cancel()
            self._timer = None
        self._finalize()

    # ── Cleanup ───────────────────────────────────────────────────────────────

    def cleanup(self):
        self.disable()   # also sets relay LOW
        if self._stop_polling:
            self._stop_polling.set()
        # Wait for the poller to finish: the controller releases the GPIO pins
        # right after this, and reading a released pin raises an error.
        if self._poll_thread and self._poll_thread is not threading.current_thread():
            self._poll_thread.join(timeout=1.0)
        self._progress_queue.put(None)  # stop progress worker
