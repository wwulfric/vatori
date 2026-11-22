"""Drive the private X server with real XTEST keyboard and pointer events."""
import ctypes as c
from ctypes.util import find_library


class Input:
    def __init__(self):
        self.x = c.CDLL(find_library("X11"))
        self.xt = c.CDLL(find_library("Xtst"))
        self.x.XOpenDisplay.restype = c.c_void_p
        display = self.x.XOpenDisplay(None)
        if not display:
            raise RuntimeError("Cannot open the isolated X display")
        self.display = c.c_void_p(display)

    def focus(self, window):
        self.x.XSetInputFocus(self.display, c.c_ulong(window), 1, 0)
        self.sync()

    def place(self, window, x, y):
        self.x.XMoveWindow(self.display, c.c_ulong(window), x, y)
        self.sync()

    def sync(self):
        self.x.XSync(self.display, 0)

    def keys(self, *names):
        codes = [self.x.XKeysymToKeycode(self.display, self.x.XStringToKeysym(s.encode())) for s in names]
        assert all(codes), names
        for code in codes:
            self.xt.XTestFakeKeyEvent(self.display, code, 1, 0)
        for code in reversed(codes):
            self.xt.XTestFakeKeyEvent(self.display, code, 0, 0)
        self.sync()

    def move(self, x, y):
        self.xt.XTestFakeMotionEvent(self.display, -1, x, y, 0)
        self.sync()

    def button(self, down):
        self.xt.XTestFakeButtonEvent(self.display, 1, int(down), 0)
        self.sync()
