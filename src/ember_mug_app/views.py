"""The instrument-panel popover (a WKWebView in an NSPopover)."""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING
from typing import Any

import objc
from AppKit import NSApplication
from AppKit import NSMakeRect
from Foundation import NSObject

from .config import log

if TYPE_CHECKING:
    from collections.abc import Callable

    from .app import EmberMenuBar

try:
    from AppKit import NSAppearance
    from AppKit import NSPopover
    from AppKit import NSScreen
    from AppKit import NSViewController
    from WebKit import WKWebView
    from WebKit import WKWebViewConfiguration

    HAVE_WEBKIT = True
except ImportError:  # WebKit bindings missing: fall back to the plain menu
    HAVE_WEBKIT = False


def _int_or_zero(value: object) -> int:
    """Read a number the web page returned (it may be missing or odd), as a whole number; 0 if it isn't one."""
    try:
        return int(float(value or 0))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


class PopoverController(NSObject):
    """Left-click on the menu bar icon: an instrument panel in a popover. Right-click: the menu."""

    def initWithApp_(self, app: EmberMenuBar) -> PopoverController | None:
        """Create the controller with its popover and web view."""
        me = objc.super(PopoverController, self).init()
        if me is None:
            return None
        me.app = app
        me.last_reload = 0.0
        me.restore_y = 0  # scroll offset to put back after a refresh, so a 10 s reload doesn't jump to the top
        me.webview = WKWebView.alloc().initWithFrame_configuration_(
            NSMakeRect(0, 0, 520, 740), WKWebViewConfiguration.alloc().init()
        )
        me.webview.setNavigationDelegate_(me)
        with contextlib.suppress(Exception):
            me.webview.setValue_forKey_(False, "drawsBackground")  # noqa: FBT003 - AppKit takes a plain bool
        controller = NSViewController.alloc().init()
        controller.setView_(me.webview)
        me.popover = NSPopover.alloc().init()
        me.popover.setContentViewController_(controller)
        me.popover.setContentSize_((520, 740))
        me.popover.setBehavior_(1)  # transient: closes on an outside click
        me.popover.setAnimates_(True)
        with contextlib.suppress(Exception):
            me.popover.setAppearance_(NSAppearance.appearanceNamed_("NSAppearanceNameVibrantDark"))
        return me

    def statusClicked_(self, sender: object) -> None:
        """Handle a click on the status item: the menu on right-click or ctrl-click, the panel otherwise."""
        event = NSApplication.sharedApplication().currentEvent()
        etype = event.type() if event is not None else 0
        control = bool(event is not None and event.modifierFlags() & (1 << 18))
        if etype in (3, 4) or control:  # right mouse down/up, or ctrl-click
            self.app.show_menu()
        else:
            self.toggle()

    @objc.python_method
    def toggle(self) -> None:
        """Show the panel, or close it if it is open."""
        if self.popover.isShown():
            self.popover.performClose_(None)
            return
        self.reload()
        button = self.app._nsapp.nsstatusitem.button()  # noqa: SLF001 - rumps keeps the status item private
        self.popover.showRelativeToRect_ofView_preferredEdge_(button.bounds(), button, 1)  # below the icon
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)  # noqa: FBT003 - AppKit takes a plain bool

    @objc.python_method
    def reload(self) -> None:
        """Reload the panel page."""
        try:
            self.webview.loadHTMLString_baseURL_(self.app.panel_html(), None)
            self.last_reload = time.time()
        except Exception:  # noqa: BLE001
            log.exception("popover render failed")

    @objc.python_method
    def maybe_refresh(self) -> None:
        """Reload the panel if it is open and has not been refreshed for ten seconds."""
        if self.popover.isShown() and time.time() - self.last_reload > 10:
            self.last_reload = time.time()  # don't re-enter while the scroll query is in flight

            def then(result: object, error: object) -> None:
                self.restore_y = _int_or_zero(result)
                self.reload()

            self.webview.evaluateJavaScript_completionHandler_("window.scrollY", then)

    def webView_didFinishNavigation_(self, webview: Any, navigation: object) -> None:  # noqa: ANN401
        """Fit the popover to the rendered page (capped to the screen) and restore the scroll offset."""
        y, self.restore_y = self.restore_y, 0

        def sized(result: object, error: object) -> None:
            h = _int_or_zero(result)
            if h > 0:
                self.fit_height(h)
            if y:
                webview.evaluateJavaScript_completionHandler_(f"window.scrollTo(0, {y})", None)

        webview.evaluateJavaScript_completionHandler_("document.documentElement.scrollHeight", sized)

    @objc.python_method
    def fit_height(self, page_height: int) -> None:
        """Resize the popover to the page height, within 420 points and the screen."""
        screen = NSScreen.mainScreen()
        cap = int(screen.visibleFrame().size.height) - 24 if screen is not None else 900
        new_h = max(420, min(page_height + 2, cap))
        if abs(new_h - self.popover.contentSize().height) > 2:
            self.popover.setContentSize_((520, new_h))

    def webView_decidePolicyForNavigationAction_decisionHandler_(
        self,
        webview: object,
        action: Any,  # noqa: ANN401 - an AppKit WKNavigationAction
        handler: Callable[[int], None],
    ) -> None:
        """Turn `embermug://` links in the panel into app actions and let any other navigation proceed."""
        try:
            url = str(action.request().URL().absoluteString())
        except Exception:  # noqa: BLE001
            url = ""
        if url.startswith("embermug://"):
            handler(0)  # cancel the navigation; we handle it
            self.app.handle_action_url(url)
        else:
            handler(1)
