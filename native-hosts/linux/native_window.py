"""GTK window actions for the platform menu and WebKit's native editor."""
from gi.repository import Gio, GLib, Gtk, WebKit


EDIT_COMMANDS = (
    ("Undo", WebKit.EDITING_COMMAND_UNDO), ("Redo", WebKit.EDITING_COMMAND_REDO),
    ("Cut", WebKit.EDITING_COMMAND_CUT), ("Copy", WebKit.EDITING_COMMAND_COPY),
    ("Paste", WebKit.EDITING_COMMAND_PASTE), ("Select All", WebKit.EDITING_COMMAND_SELECT_ALL),
)


def install_window_actions(window, quit_host):
    # The window owns its actions and title bar. Their callbacks must not
    # retain it after GTK destroys the toplevel.
    window_ref = window.weak_ref()
    group = Gio.SimpleActionGroup()
    window.insert_action_group("desktop", group)
    shortcuts = Gtk.ShortcutController()
    shortcuts.set_scope(Gtk.ShortcutScope.MANAGED)
    window.add_controller(shortcuts)

    def shortcut(trigger, name):
        shortcuts.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string(trigger),
                                                 Gtk.NamedAction.new("desktop." + name)))

    menu = Gio.Menu()
    edit = Gio.Menu()
    edit_actions = []

    def activate_edit(_action, _parameter, command):
        owner = window_ref()
        if owner is not None and owner.get_child() is not None:
            owner.get_child().execute_editing_command(command)

    for label, command in EDIT_COMMANDS:
        action = Gio.SimpleAction.new(command.lower(), None)
        action.connect("activate", activate_edit, command)
        group.add_action(action)
        edit.append(label, "desktop." + action.get_name())
        edit_actions.append((action, command))
    menu.append_section("Edit", edit)
    shortcut("<Control>z", "undo")
    shortcut("<Control><Shift>z", "redo")
    application = Gio.Menu()
    for label, name, key, callback in (
        ("Close Window", "close", "<Control>w", lambda: window_ref().close()),
        ("Quit", "quit", "<Control>q", quit_host),
    ):
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", lambda _, __, invoke: invoke(), callback)
        group.add_action(action)
        application.append(label, "desktop." + name)
        shortcut(key, name)
    menu.append_section(None, application)
    popover = Gtk.PopoverMenu.new_from_model(menu)

    def can_edit(webview, result, context):
        action, menu_popover = context
        owner = window_ref()
        if owner is None or webview != owner.get_child() or not menu_popover.get_visible():
            return
        try:
            action.set_enabled(webview.can_execute_editing_command_finish(result))
        except GLib.Error:
            action.set_enabled(False)

    def validate(menu_popover):
        owner = window_ref()
        if owner is None or owner.get_child() is None:
            return
        view = owner.get_child()
        for action, command in edit_actions:
            action.set_enabled(False)
            view.can_execute_editing_command(command, None, can_edit, (action, menu_popover))

    def restore_shortcuts(_):
        for action, _command in edit_actions:
            action.set_enabled(True)

    popover.connect("show", validate)
    popover.connect("hide", restore_shortcuts)
    button = Gtk.MenuButton(icon_name="open-menu-symbolic", tooltip_text="Application menu")
    button.set_popover(popover)
    bar = Gtk.HeaderBar()
    bar.pack_end(button)
    window.set_titlebar(bar)
