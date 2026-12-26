"""F8 while the game is in front: Turkish dub off / on, whatever vodka build is running.

Builds without the dub patch never send `mod:N`, so the player watches the key itself.
The choice is kept in a file and used again at the next start.
"""
import ctypes
import logging
import threading
from pathlib import Path

VK_F8 = 0x77
POLL_SEC = 0.03
MODE_OFF, MODE_ON = 0, 1


def f8_down() -> bool:
    return bool(ctypes.windll.user32.GetAsyncKeyState(VK_F8) & 0x8000)


def game_in_front() -> bool:
    import psutil
    pid = ctypes.c_ulong()
    ctypes.windll.user32.GetWindowThreadProcessId(ctypes.windll.user32.GetForegroundWindow(), ctypes.byref(pid))
    try:
        return psutil.Process(pid.value).name().lower() in ('vodka.exe', 'vodka-coop.exe')
    except (psutil.Error, ValueError):
        return False


def beep(on: bool) -> None:
    import winsound
    winsound.Beep(1200 if on else 500, 180)


class F8Toggle:
    def __init__(self, service, state_file: Path, *, key=f8_down, in_front=game_in_front, sound=beep):
        self._service, self._file = service, state_file
        self._key, self._in_front, self._sound = key, in_front, sound
        self._was_down = False
        # A patched build handles F8 itself and sends its mode: then this one stays out.
        self.game_sends_mode = False

    def load(self) -> None:
        try:
            off = self._file.read_text(encoding='ascii').strip() == '0'
        except OSError:
            off = False
        self._service.set_mode(MODE_OFF if off else MODE_ON)

    def poll(self) -> None:
        down = self._key()
        pressed, self._was_down = down and not self._was_down, down
        if not pressed or self.game_sends_mode or not self._in_front():
            return
        mode = MODE_ON if self._service.mode == MODE_OFF else MODE_OFF
        self._service.set_mode(mode)
        logging.info('F8: dub %s', 'on' if mode else 'off')
        try:
            self._file.write_text(str(mode), encoding='ascii')
            self._sound(mode == MODE_ON)
        except (OSError, RuntimeError) as exc:
            logging.warning('F8: %s', exc)

    def run(self, done: threading.Event) -> None:
        while not done.wait(POLL_SEC):
            self.poll()
