"""Register a notification service on the acceptance runner's private bus."""
from gi.repository import Gio, GLib


class Notifications:
    name = "org.freedesktop.Notifications"
    path = "/org/freedesktop/Notifications"

    def __init__(self):
        notify_args = "".join(f'<arg type="{t}" direction="in"/>' for t in
                              ("s", "u", "s", "s", "s", "as", "a{sv}", "i"))
        xml = (f'<node><interface name="{self.name}"><method name="Notify">{notify_args}'
               '<arg type="u" direction="out"/></method><method name="CloseNotification">'
               '<arg type="u" direction="in"/></method></interface></node>')
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.bus.register_object(self.path, Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0],
                                 self.call, None, None)
        result = self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                    "org.freedesktop.DBus", "RequestName",
                                    GLib.Variant("(su)", (self.name, 4)), GLib.VariantType("(u)"),
                                    Gio.DBusCallFlags.NONE, 5000, None)
        assert result.unpack() == (1,), "Cannot acquire the private notification service"
        self.messages = []
        self.closed = []
        self.pending = None

    def call(self, _, sender, path, interface, method, parameters, request):
        if method == "Notify":
            self.messages.append(parameters.unpack())
            self.pending = request
        elif method == "CloseNotification":
            self.closed.append(parameters.unpack()[0])
            request.return_value(None)

    def reply(self, identifier):
        self.pending.return_value(GLib.Variant("(u)", (identifier,)))
        self.pending = None
