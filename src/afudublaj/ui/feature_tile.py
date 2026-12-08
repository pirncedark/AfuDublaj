"""Home-page tile for "match the speaker's voice": a toggle switch, a NEW badge and a live status chip."""
from PySide6.QtCore import Property, QEasingCurve, QPropertyAnimation, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QAbstractButton, QFrame, QHBoxLayout, QLabel, QSlider, QVBoxLayout

from afudublaj.i18n import t

ACCENT = '#5B6CF8'
VIOLET = '#7C3AED'
VIOLET_BG = 'rgba(124,58,237,0.12)'
VIOLET_BORDER = 'rgba(124,58,237,0.40)'
FEMALE = '#F472B6'
MALE = '#60A5FA'
# chip fills: the accent at low opacity
FILL = {FEMALE: (244, 114, 182, 38), MALE: (96, 165, 250, 38), '#9CA3AF': (156, 163, 175, 30)}
TEXT = '#E2E8F0'
TEXT2 = '#9CA3AF'
TRACK_OFF = '#1C2333'

class ToggleSwitch(QAbstractButton):
    """An on/off switch with a sliding knob."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._offset = 0.0
        self._anim = QPropertyAnimation(self, b'offset', self)
        self._anim.setDuration(160)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.toggled.connect(self._animate)

    def sizeHint(self):
        return QSize(46, 26)

    def _animate(self, checked):
        self._anim.stop()
        self._anim.setStartValue(self._offset)
        self._anim.setEndValue(1.0 if checked else 0.0)
        self._anim.start()

    def set_checked_silently(self, checked):
        self.blockSignals(True)
        self.setChecked(checked)
        self.blockSignals(False)
        self._offset = 1.0 if checked else 0.0
        self.update()

    def get_offset(self):
        return self._offset

    def set_offset(self, value):
        self._offset = value
        self.update()

    offset = Property(float, get_offset, set_offset)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = min(46.0, self.width() - 2), min(26.0, self.height() - 2)
        r = QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h)
        on, off = QColor(ACCENT), QColor(TRACK_OFF)
        track = QColor(
            int(off.red() + (on.red() - off.red()) * self._offset),
            int(off.green() + (on.green() - off.green()) * self._offset),
            int(off.blue() + (on.blue() - off.blue()) * self._offset),
        )
        if not self.isEnabled():
            track.setAlpha(90)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        d = r.height() - 6
        x = r.left() + 3 + (r.width() - d - 6) * self._offset
        p.setBrush(QColor('#ffffff' if self.isEnabled() else '#6B7280'))
        p.drawEllipse(QRectF(x, r.top() + 3, d, d))
        if self.hasFocus():
            p.setPen(QPen(QColor('#E2E8F0'), 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), r.height() / 2, r.height() / 2)


class Pill(QLabel):
    """A label drawn as a rounded pill (Qt stylesheets don't round QLabel corners reliably)."""

    def __init__(self, text='', parent=None):
        super().__init__(text, parent)
        self._fill, self._border = QColor(0, 0, 0, 0), QColor(0, 0, 0, 0)
        self.setContentsMargins(9, 2, 9, 2)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def set_colors(self, text, fill, border=None):
        """fill/border: '#rrggbb' or an (r, g, b, alpha) tuple."""
        to_color = lambda c: QColor(*c) if isinstance(c, tuple) else QColor(c)  # noqa: E731
        self._fill, self._border = to_color(fill), to_color(border or fill)
        self.setStyleSheet(f'color: {text}; background: transparent; border: none;')
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(self._border)
        p.setBrush(self._fill)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        p.end()
        super().paintEvent(event)


class SpeakerVoiceTile(QFrame):
    """Shows the feature on the home page; emits toggled(bool) when the user flips the switch."""

    toggled = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('speaker_tile')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            f'QFrame#speaker_tile {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {VIOLET_BG}, stop:1 transparent);'
            f' border: 1px solid {VIOLET_BORDER}; border-radius: 12px; }}'
            'QLabel#tile_text { background: transparent; border: none; }')
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(12)

        icon = QLabel('🎭')
        icon.setFixedSize(40, 40)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setStyleSheet(f'QLabel {{ background: {VIOLET_BG}; border: 1px solid {VIOLET_BORDER}; border-radius: 10px; font-size: 20px; }}')
        lay.addWidget(icon, alignment=Qt.AlignmentFlag.AlignVCenter)

        text = QVBoxLayout()
        text.setSpacing(3)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self._title = QLabel(t('Speaker-aware voice'))
        self._title.setObjectName('tile_text')
        self._title.setStyleSheet(f'color: {TEXT}; font-size: 14px; font-weight: 700;')
        title_row.addWidget(self._title)
        self._badge = Pill(t('NEW'))
        self._badge.setContentsMargins(7, 1, 7, 1)
        font = self._badge.font()
        font.setPixelSize(9)
        font.setBold(True)
        font.setLetterSpacing(font.SpacingType.AbsoluteSpacing, 0.6)
        self._badge.setFont(font)
        self._badge.set_colors('#0E1117', ACCENT)
        title_row.addWidget(self._badge, alignment=Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch()
        text.addLayout(title_row)
        self._subtitle = QLabel(t("A woman's line in a female voice, a man's in a male voice — automatically."))
        self._subtitle.setWordWrap(True)
        self._subtitle.setObjectName('tile_text')
        self._subtitle.setStyleSheet(f'color: {TEXT2}; font-size: 12px;')
        text.addWidget(self._subtitle)
        lay.addLayout(text, 1)

        self._chip = Pill()
        font = self._chip.font()
        font.setPixelSize(11)
        font.setWeight(font.Weight.DemiBold)
        self._chip.setFont(font)
        self._chip.setContentsMargins(10, 3, 10, 3)
        self._chip.setVisible(False)
        lay.addWidget(self._chip, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.switch = ToggleSwitch()
        self.switch.setToolTip(t('Listens to the game or video (nothing is recorded), detects whether a man or a woman is speaking '
                                 'and uses a matching voice. Downloads a ~60 MB model and the extra voices on first use.'))
        self.switch.toggled.connect(self.toggled)
        lay.addWidget(self.switch, alignment=Qt.AlignmentFlag.AlignVCenter)

    def set_checked(self, checked):
        self.switch.set_checked_silently(checked)

    def set_supported(self, supported):
        self.switch.setEnabled(supported)
        if not supported:
            self._subtitle.setText(t('Requires Windows 10 version 2004 or later.'))

    def set_new(self, is_new):
        self._badge.setVisible(is_new)

    def set_status(self, state):
        """state: None (hidden) | 'listening' | 'female' | 'male' | 'default'."""
        if state is None:
            self._chip.setVisible(False)
            return
        text, color = {
            'listening': (t('Listening…'), TEXT2),
            'female': ('♀  ' + t('Female voice'), FEMALE),
            'male': ('♂  ' + t('Male voice'), MALE),
            'default': (t('Default voice'), TEXT2),
        }[state]
        self._chip.setText(text)
        self._chip.set_colors(color, FILL[color], color)
        self._chip.setVisible(True)


_GTA6_SURFACE = '#161B27'
_GTA6_BORDER = '#2A344A'
_GTA6_GREEN = '#10B981'
_GTA6_RED = '#EF4444'
_GTA6_STATUS_FILL = {
    TEXT2: (156, 163, 175, 30),
    _GTA6_GREEN: (16, 185, 129, 36),
    _GTA6_RED: (239, 68, 68, 36),
}


class Gta6VoiceTile(QFrame):
    """Home-page card for GTA6 Turkish voice playback: one switch + volume slider."""

    toggled = Signal(bool)
    volume_changed = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('gta6_tile')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            f'QFrame#gta6_tile {{ background: {_GTA6_SURFACE}; border: 1px solid {_GTA6_BORDER}; border-radius: 12px; }}'
            'QLabel#tile_text { background: transparent; border: none; }'
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(12)

        icon = QLabel('🎙')
        icon.setFixedSize(40, 40)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setStyleSheet(f'QLabel {{ background: {TRACK_OFF}; border: 1px solid {_GTA6_BORDER}; border-radius: 10px; font-size: 19px; }}')
        top.addWidget(icon, alignment=Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setSpacing(3)
        self._title = QLabel(t('GTA6 Turkish Voice'))
        self._title.setObjectName('tile_text')
        self._title.setStyleSheet(f'color: {TEXT}; font-size: 14px; font-weight: 700;')
        text_col.addWidget(self._title)
        self._subtitle = QLabel(t('Speaks in-game character dialogue aloud in Turkish.'))
        self._subtitle.setWordWrap(True)
        self._subtitle.setObjectName('tile_text')
        self._subtitle.setStyleSheet(f'color: {TEXT2}; font-size: 12px;')
        text_col.addWidget(self._subtitle)
        top.addLayout(text_col, 1)

        self._chip = Pill()
        chip_font = self._chip.font()
        chip_font.setPixelSize(11)
        chip_font.setWeight(chip_font.Weight.DemiBold)
        self._chip.setFont(chip_font)
        self._chip.setContentsMargins(10, 3, 10, 3)
        self._chip.setVisible(False)
        top.addWidget(self._chip, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.switch = ToggleSwitch()
        self.switch.setMinimumSize(48, 48)
        self.switch.setAccessibleName(t('GTA6 Turkish Voice'))
        self.switch.setToolTip(t('Turn GTA6 Turkish dialogue voice on or off.'))
        self.switch.toggled.connect(self.toggled)
        top.addWidget(self.switch, alignment=Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(top)

        vol_row = QHBoxLayout()
        vol_row.setSpacing(8)
        vol_lbl = QLabel(t('Volume:'))
        vol_lbl.setObjectName('tile_text')
        vol_lbl.setStyleSheet(f'color: {TEXT2}; font-size: 12px;')
        self._slider = QSlider(Qt.Orientation.Horizontal)
        self._slider.setRange(0, 100)
        self._slider.setValue(100)
        self._slider.setMinimumHeight(24)
        self._slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._slider.setAccessibleName(t('GTA6 voice volume'))
        self._vol_val = QLabel('%100')
        self._vol_val.setObjectName('tile_text')
        self._vol_val.setStyleSheet(f'color: {TEXT2}; font-size: 12px; min-width: 38px;')
        self._vol_val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._slider.valueChanged.connect(self._on_slider_changed)
        vol_row.addWidget(vol_lbl)
        vol_row.addWidget(self._slider, 1)
        vol_row.addWidget(self._vol_val)
        root.addLayout(vol_row)

        self._error_lbl = QLabel()
        self._error_lbl.setWordWrap(True)
        self._error_lbl.setObjectName('tile_text')
        self._error_lbl.setStyleSheet(f'color: {_GTA6_RED}; font-size: 12px;')
        self._error_lbl.setVisible(False)
        root.addWidget(self._error_lbl)

    def _on_slider_changed(self, value: int) -> None:
        self._vol_val.setText(f'%{value}')
        self.volume_changed.emit(value)

    def set_checked(self, checked: bool) -> None:
        self.switch.set_checked_silently(checked)

    def set_volume(self, volume: int) -> None:
        clamped = max(0, min(100, int(volume)))
        self._slider.blockSignals(True)
        self._slider.setValue(clamped)
        self._slider.blockSignals(False)
        self._vol_val.setText(f'%{clamped}')

    def set_status(self, state: str, error: str = '') -> None:
        """state: 'off' | 'listening' | 'playing' | 'error'."""
        if state == 'off':
            self._chip.setVisible(False)
            self._error_lbl.setVisible(False)
            return
        label, color = {
            'listening': (t('Listening…'), TEXT2),
            'playing': (t('Speaking'), _GTA6_GREEN),
            'error': (t('Problem'), _GTA6_RED),
        }.get(state, (t('Listening…'), TEXT2))
        self._chip.setText(label)
        self._chip.set_colors(color, _GTA6_STATUS_FILL[color], color)
        self._chip.setVisible(True)
        if state == 'error' and error:
            self._error_lbl.setText(error)
            self._error_lbl.setVisible(True)
        else:
            self._error_lbl.setVisible(False)
