#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the real Ayatana daemon on an isolated D-Bus session."""
import contextlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import dbus
from dbus.mainloop.glib import DBusGMainLoop
import dbus.service
import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib

WATCHER = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
ITEM = "org.kde.StatusNotifierItem"
APP_SERVICE = "org.ayatana.indicator.application"
APP_PATH = "/org/ayatana/indicator/application/service"
PROPS = "org.freedesktop.DBus.Properties"
TEST_HOST = "org.example.IndicatorFixture"
TEST_CONTROL = TEST_HOST + ".Control"


def pixmap(argb, size=16):
    return dbus.Array(
        [dbus.Struct((dbus.Int32(size), dbus.Int32(size), dbus.ByteArray(bytes(argb) * (size * size))))],
        signature="(iiay)",
    )


class Fixture(dbus.service.Object):
    def __init__(self, connection, path, properties):
        super().__init__(connection, path)
        self.properties = properties

    @dbus.service.method(PROPS, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        return self.properties if interface == ITEM else {}

    @dbus.service.signal(PROPS, signature="sa{sv}as")
    def PropertiesChanged(self, interface, changed, invalidated):
        pass

    @dbus.service.method(TEST_CONTROL, in_signature="s", out_signature="")
    def Change(self, state):
        if state == "normal-pixmap":
            changed = {"Status": dbus.String("Active"), "IconName": dbus.String(""), "IconPixmap": pixmap([0xff, 0x29, 0xaa, 0x11], 32)}
        elif state == "named":
            changed = {"Status": dbus.String("Active"), "IconName": dbus.String("network-transmit-receive")}
        else:
            changed = {"Status": dbus.String(state)}
        self.properties.update(changed)
        self.PropertiesChanged(ITEM, changed, [])


def mock_clients():
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    owner = dbus.service.BusName(TEST_HOST, bus=bus)
    watcher = dbus.Interface(bus.get_object(WATCHER, WATCHER_PATH), WATCHER)
    menu_path = dbus.ObjectPath("/MenuBar")
    base = {"Status": dbus.String("Active"), "Category": dbus.String("ApplicationStatus")}
    items = {
        "/StatusNotifierItem": {
            "Id": dbus.String("chrome_status_icon_1"),
            "Title": dbus.String(""),
            "ToolTip": dbus.Struct(("", dbus.Array([], signature="(iiay)"), "Tray example", ""), signature="sa(iiay)ss"),
            "IconPixmap": pixmap([0xc0, 0xa0, 0x30, 0x19]),
            "AttentionIconPixmap": pixmap([0xff, 0x12, 0x34, 0x56]),
            "Menu": menu_path,
        },
        "/NamedItem": {
            "Id": dbus.String("named"),
            "IconName": dbus.String("network-wireless"),
            "IconThemePath": dbus.String("/example/theme"),
            "Menu": menu_path,
        },
        "/OptionalMenuItem": {
            "Id": dbus.String("optional-menu"),
            "IconName": dbus.String(""),
            "IconPixmap": pixmap([0xff, 0x81, 0x50, 0x04]),
        },
        "/InvalidPixmap": {
            "Id": dbus.String("invalid-pixmap"),
            "IconPixmap": dbus.Array([dbus.Struct((dbus.Int32(160000), dbus.Int32(160000), dbus.ByteArray(b"\x00")))], signature="(iiay)"),
            "Menu": menu_path,
        },
    }
    fixtures = [Fixture(bus, path, {**base, **properties}) for path, properties in items.items()]
    watcher.RegisterStatusNotifierItem(TEST_HOST)
    for path in list(items)[1:]:
        watcher.RegisterStatusNotifierItem(path)
    GLib.MainLoop().run()


def eventually(read, ready):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        try:
            value = read()
            if ready(value):
                return value
        except dbus.DBusException:
            pass
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for the expected indicator state")


def assert_pixel(icon, rgba):
    image = GdkPixbuf.Pixbuf.new_from_file(str(icon))
    assert tuple(image.get_pixels()[:4]) == rgba, (icon, tuple(image.get_pixels()[:4]))


def run_tests(executable):
    bus = dbus.SessionBus()
    runtime = tempfile.TemporaryDirectory(prefix="ayatana-sni-test-")
    service = subprocess.Popen([executable], env={**os.environ, "XDG_RUNTIME_DIR": runtime.name})
    fixture = None
    image_path = None
    try:
        eventually(lambda: bus.name_has_owner(WATCHER), bool)
        app = dbus.Interface(bus.get_object(APP_SERVICE, APP_PATH), APP_SERVICE + ".service")

        def rows():
            return {str(row[8]): row for row in app.GetApplications()}

        fixture = subprocess.Popen([sys.executable, __file__, "--mock"])
        state = eventually(rows, lambda apps: len(apps) == 4)
        bitmap = state["chrome_status_icon_1"]
        image_path = Path(str(bitmap[0]))
        assert image_path.is_file() and bitmap[3] == "/MenuBar" and bitmap[11] == "Tray example"
        assert_pixel(bitmap[0], (0xa0, 0x30, 0x19, 0xc0))
        assert state["named"][0] == "network-wireless" and state["named"][4] == "/example/theme"
        assert state["optional-menu"][3] == "/"
        assert_pixel(state["optional-menu"][0], (0x81, 0x50, 0x04, 0xff))
        assert state["invalid-pixmap"][0] == "application-x-executable"

        change = dbus.Interface(bus.get_object(TEST_HOST, "/StatusNotifierItem"), TEST_CONTROL).Change
        change("NeedsAttention")
        attention = eventually(rows, lambda apps: apps["chrome_status_icon_1"][0] != str(image_path))
        assert_pixel(attention["chrome_status_icon_1"][0], (0x12, 0x34, 0x56, 0xff))
        change("Passive")
        eventually(rows, lambda apps: "chrome_status_icon_1" not in apps)
        change("normal-pixmap")
        normal = eventually(rows, lambda apps: "chrome_status_icon_1" in apps)
        assert_pixel(normal["chrome_status_icon_1"][0], (0x29, 0xaa, 0x11, 0xff))
        assert not image_path.exists()
        image_path = Path(str(normal["chrome_status_icon_1"][0]))
        change("named")
        eventually(rows, lambda apps: apps["chrome_status_icon_1"][0] == "network-transmit-receive")
        assert not image_path.exists()
        fixture.terminate()
        fixture.wait(timeout=3)
        eventually(rows, lambda apps: not apps)
        image_path = Path(str(state["optional-menu"][0]))
        assert not image_path.exists()
        print("PASS: names and theme paths, ARGB pixmaps, optional menus, invalid dimensions, attention/passive, PropertiesChanged, and removal.")
    finally:
        if fixture is not None and fixture.poll() is None:
            fixture.terminate()
            fixture.wait(timeout=3)
        service.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            service.wait(timeout=3)
        if service.poll() is None:
            service.kill()
            service.wait()
        if image_path is not None:
            assert not image_path.parent.exists(), "Icon cache was not cleaned up"
        runtime.cleanup()


if __name__ == "__main__":
    if sys.argv[1] == "--mock":
        mock_clients()
    else:
        run_tests(sys.argv[1])
