"""Load development assets from the CLI-managed loopback Vite origin."""
import re
from urllib.parse import urlsplit

import gi

gi.require_version("Soup", "3.0")
from gi.repository import Gio, GLib, Soup, WebKit


class DevelopmentServer:
    def __init__(self, config):
        self.origin = config["origin"]
        self.entry = config["entryPath"]
        if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", self.origin) or not urlsplit(self.origin).port:
            raise ValueError("Invalid Vite loopback origin")
        if not self.entry.startswith("/") or self.entry.startswith("//") or ".." in self.entry.split("/"):
            raise ValueError("Invalid Vite entry path")
        self.session = Soup.Session(timeout=15)

    def serve(self, request, prepare_html):
        uri = urlsplit(request.get_uri())
        headers = request.get_http_headers()
        entry = uri.path == "/" or (headers and "text/html" in (headers.get_one("Accept") or ""))
        path = self.entry if entry else uri.path
        url = self.origin + path + ("?" + uri.query if uri.query else "")
        message = Soup.Message.new("GET", url)
        message.add_flags(Soup.MessageFlags.NO_REDIRECT)

        def received(session, result):
            try:
                data = session.send_and_read_finish(result)
                mime = message.get_response_headers().get_one("Content-Type") or "application/octet-stream"
                if entry and mime.startswith("text/html"):
                    data = GLib.Bytes.new(prepare_html(data.get_data()))
                response = WebKit.URISchemeResponse.new(Gio.MemoryInputStream.new_from_bytes(data), data.get_size())
                response.set_content_type(mime)
                response.set_status(message.get_status(), None)
                request.finish_with_response(response)
            except GLib.Error as error:
                request.finish_error(error)
        self.session.send_and_read_async(message, GLib.PRIORITY_DEFAULT, None, received)
