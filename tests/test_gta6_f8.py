import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
from gta6_f8 import F8Toggle


class Service:
    mode = 1

    def set_mode(self, mode):
        self.mode = mode


def test_f8_turns_off_and_on_once_per_press_and_is_kept(tmp_path):
    s, state, sounds = Service(), {'down': False, 'front': True}, []
    f8 = F8Toggle(s, tmp_path / 'm.txt', key=lambda: state['down'], in_front=lambda: state['front'], sound=sounds.append)
    f8.load()
    assert s.mode == 1

    def press():
        state['down'] = True
        f8.poll()
        f8.poll()  # held: no second toggle
        state['down'] = False
        f8.poll()

    press()
    assert s.mode == 0
    again = Service()
    F8Toggle(again, tmp_path / 'm.txt').load()
    assert again.mode == 0
    press()
    assert s.mode == 1 and sounds == [False, True]
    state['front'] = False
    press()
    assert s.mode == 1
    state['front'], f8.game_sends_mode = True, True
    press()
    assert s.mode == 1
