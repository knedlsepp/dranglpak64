"""
drink-dispenser — Dispense drinks on GPIO pins based on game events.

Reads JSON events from stdin (piped from another process).

Expected JSON format (one object per line):
    {"event": "hit_banana", "playerIndex": 2}

Behaviour:
- Events in ALLOWLIST for a known playerIndex activate the player's GPIO pin.
- The pin stays ACTIVE for 1.5 s after the *last* event for that pin.
- Events arriving while the pin is already ACTIVE extend the deadline rather
    than toggling the pin off and on again.
- Non-JSON lines and events not in ALLOWLIST are silently ignored (logged).
- Bursts of lines are ignored, see BURST_LINES.

"""

import collections
import json
import logging
import socket
import sys
import threading
import time

import gpiod
import gpiod.line

logging.basicConfig(level=logging.INFO)


PLAYER_TO_GPIO: dict[int, int] = {
    0: 5,
    1: 6,
    2: 13,
    3: 16,
    4: 19,
    5: 20,
    6: 21,
    7: 26,
}

EVENT_DURATIONS: dict[str, float] = {
    "driving_spinout": 1.5,
    "early_start_spinout": 1.5,
    "explosion_crash": 1.5,
    "hit_bomb": 1.5,
    "hit_bus": 1.5,
    "balloon_lost": 1.5,
    "crash_spinout": 1.5,
    "hit_car": 1.5,
    "hit_chain_chomp": 1.5,
    "hit_fake_item_box": 1.5,
    "hit_snowman": 1.5,
    "hit_train": 1.5,
    "hit_truck": 1.5,
    "fell_in_lava": 1.5,
    "fell_in_water": 1.5,
    "high_tumble": 1.5,
    "hit_banana": 1.5,
    "hit_blue_shell": 1.5,
    "hit_by_star": 1.5,
    "hit_mole": 1.5,
    "hit_paddle_boat": 1.5,
    "hit_red_shell": 1.5,
    "lightning_strike": 1.5,
    "low_tumble": 1.5,
    "negroni_code": 0.1,
    "spinout": 1.5,
    "squished": 1.5,
    "terrain_tumble": 1.5,
    # FIXME: if player hits CPU
    # issue # {"event":"star_hit", "ownerIndex":2, "playerIndex":0,
    # "isHumanOwner":false, "isHumanPlayer":true}
}

EVENT_DELAYS: dict[str, float] = {
    "driving_spinout": 0.3,
    "early_start_spinout": 0.3,
    "explosion_crash": 0.3,
    "hit_bomb": 0.3,
    "hit_bus": 0.3,
    "balloon_lost": 0.3,
    "crash_spinout": 0.3,
    "hit_car": 0.3,
    "hit_chain_chomp": 0.3,
    "hit_fake_item_box": 0.3,
    "hit_snowman": 0.3,
    "hit_train": 0.3,
    "hit_truck": 0.3,
    "fell_in_lava": 0.3,
    "fell_in_water": 0.3,
    "high_tumble": 0.3,
    "hit_banana": 0.3,
    "hit_blue_shell": 0.3,
    "hit_by_star": 0.3,
    "hit_mole": 0.3,
    "hit_paddle_boat": 0.3,
    "hit_red_shell": 0.3,
    "lightning_strike": 0.3,
    "low_tumble": 0.3,
    # Not 0: a replay burst (see BURST_LINES) gets noticed before any pump starts
    "negroni_code": 0.1,
    "spinout": 0.3,
    "squished": 0.3,
    "terrain_tumble": 0.3,
}

# Switching off the N64 makes the SummerCart64 replay its whole IS-Viewer buffer:
# hundreds of old events within a fraction of a second. A game never sends more
# than a few per frame, so this many lines within BURST_SECONDS are a replay.
# Its events are ignored until no line came for BURST_QUIET_SECONDS.
BURST_LINES: int = 30
BURST_SECONDS: float = 0.2
BURST_QUIET_SECONDS: float = 1.0

# drangl-dashboard listens here for dispensed drinks and race progress.
DASHBOARD_ADDR: tuple[str, int] = ("127.0.0.1", 6464)
DASHBOARD_ONLY_EVENTS: set[str] = {
    "game_start", "race_start", "race_finish", "battle_out", "battle_win", "race_over",
    "audience_steal", "audience_goggles",
}

GPIO_CHIP: str = "/dev/gpiochip0"
CONSUMER: str = "drink-dispenser"


def init_gpio() -> gpiod.LineRequest:
    config = {
        pin: gpiod.LineSettings(
            active_low=True,
            direction=gpiod.line.Direction.OUTPUT,
            output_value=gpiod.line.Value.INACTIVE,
        )
        for pin in PLAYER_TO_GPIO.values()
    }
    request = gpiod.request_lines(GPIO_CHIP, config=config, consumer=CONSUMER)
    logging.info("GPIO initialized — all pins set to INACTIVE")
    return request


class PinController:
    """Keeps a GPIO pin ACTIVE until ON_DURATION seconds after the last event."""

    def __init__(self, pin: int, request: gpiod.LineRequest) -> None:
        self._pin = pin
        self._request = request
        self._lock = threading.Lock()
        self._deadline: float | None = None
        self._active = False
        self._timer: threading.Timer | None = None
        self._activation_timer: threading.Timer | None = None

    def trigger(self, delay: float, duration: float) -> None:
        """Activate the pin after delay, then keep it ACTIVE for duration."""
        new_deadline = float(time.monotonic() + delay + duration)
        with self._lock:
            self._deadline = new_deadline
            if not self._active:
                self._active = True
                self._activation_timer = threading.Timer(delay, self._activate_and_schedule, [duration])
                self._activation_timer.daemon = True
                self._activation_timer.start()
                logging.info(f"GPIO {self._pin} scheduled to turn ON after {delay}s")
            else:
                # Already active, just extend the deadline (set above)
                if self._activation_timer is not None:
                    # About to turn ON: keep that time. Postponing it on every
                    # event kept a held negroni code (an event every frame)
                    # from ever starting the pump.
                    pass
                else:
                    # Pin is physically active, just extend the deadline
                    self._reschedule_locked(duration)

    def _activate_and_schedule(self, duration: float) -> None:
        """Activate the pin and schedule turn-off after duration."""
        with self._lock:
            self._activation_timer = None
            self._request.set_value(self._pin, gpiod.line.Value.ACTIVE)
            logging.info(f"GPIO {self._pin} ON (after delay)")
            self._reschedule_locked(duration)

    def turn_off(self) -> None:
        """Unconditionally deactivate the pin (used during shutdown)."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if self._activation_timer is not None:
                self._activation_timer.cancel()
                self._activation_timer = None
            self._deadline = None
            self._active = False
            self._request.set_value(self._pin, gpiod.line.Value.INACTIVE)

    def _reschedule_locked(self, duration: float) -> None:
        if self._timer is not None:
            self._timer.cancel()
        remaining = (
            max(0.0, self._deadline - time.monotonic())
            if self._deadline is not None
            else duration
        )
        self._timer = threading.Timer(remaining, self._maybe_turn_off)
        self._timer.daemon = True
        self._timer.start()

    def _maybe_turn_off(self) -> None:
        with self._lock:
            if self._deadline is not None and time.monotonic() < self._deadline:
                # Timer fired slightly early; a fresh timer is already armed.
                return
            if self._active:
                self._active = False
                self._deadline = None
                self._request.set_value(self._pin, gpiod.line.Value.INACTIVE)
                logging.info(f"GPIO {self._pin} OFF")
            self._timer = None


def notify_dashboard(sock: socket.socket, data: dict) -> None:
    """Fire-and-forget: dispensing must never depend on the dashboard."""
    try:
        sock.sendto(json.dumps(data).encode(), DASHBOARD_ADDR)
    except OSError:
        pass


def main() -> None:
    line_request = init_gpio()
    controllers = {
        player: PinController(pin, line_request)
        for player, pin in PLAYER_TO_GPIO.items()
    }
    dashboard_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    dashboard_sock.setblocking(False)
    recent_lines: collections.deque[float] = collections.deque(maxlen=BURST_LINES)
    replay_until = 0.0

    try:
        for raw_line in sys.stdin:
            now = time.monotonic()
            recent_lines.append(now)
            if now < replay_until:
                replay_until = now + BURST_QUIET_SECONDS
                continue
            if len(recent_lines) == BURST_LINES and now - recent_lines[0] < BURST_SECONDS:
                logging.warning("Burst of lines (N64 switched off?), ignoring it and stopping all pumps")
                for ctrl in controllers.values():
                    ctrl.turn_off()
                replay_until = now + BURST_QUIET_SECONDS
                continue
            raw_line = raw_line.strip()
            if not raw_line:
                continue

            try:
                data = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            # Valid JSON need not be an object, e.g. a line "123" from the game
            if not isinstance(data, dict):
                continue

            logging.info(f"Got event: {raw_line}")

            event = data.get("event")
            if event is None:
                continue
            if event in DASHBOARD_ONLY_EVENTS:
                notify_dashboard(dashboard_sock, data)
                continue
            if event not in EVENT_DURATIONS:
                logging.info(f"Event '{event}' not in event durations, skipping")
                continue

            player_index = data.get("playerIndex")
            if player_index is None:
                continue

            ctrl = controllers.get(player_index)
            if ctrl is None:
                continue

            gpio_pin = PLAYER_TO_GPIO[player_index]
            duration = EVENT_DURATIONS[event]
            delay = EVENT_DELAYS[event]
            logging.info(
                f"Dispensing drink for Player #{player_index} (event: {event}, gpio: {gpio_pin}, delay: {delay}s, duration: {duration}s)"
            )
            ctrl.trigger(delay, duration)
            notify_dashboard(dashboard_sock, {"event": event, "playerIndex": player_index, "duration": duration})

    except KeyboardInterrupt:
        pass
    finally:
        for ctrl in controllers.values():
            ctrl.turn_off()
        line_request.release()
        logging.info("GPIO released — all pins INACTIVE")


if __name__ == "__main__":
    main()
