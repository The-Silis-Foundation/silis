import os
from PyQt6.QtWidgets import QWidget, QVBoxLayout
from PyQt6.QtCore import QUrl

try:
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    from PyQt6.QtWebEngineCore import QWebEnginePage
    _WEBENGINE_AVAILABLE = True
    _WEBENGINE_IMPORT_ERROR = None
except Exception as _we_exc:
    import sys as _sys
    _WEBENGINE_AVAILABLE = False
    _WEBENGINE_IMPORT_ERROR = _we_exc
    QWebEngineView = None
    QWebEnginePage = None
    print(f"[UI-TRACE] SharedWebEngineManager QtWebEngine import failed: {_we_exc}", file=_sys.stderr, flush=True)


if _WEBENGINE_AVAILABLE and QWebEnginePage is not None:
    class SilisWebEnginePage(QWebEnginePage):
        """
        Custom WebEnginePage that forwards JavaScript console messages
        to registered message handlers (e.g. for ROHD Flutter bridge).
        """
        def __init__(self, parent=None):
            super().__init__(parent)
            self.message_handlers = []

        def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID):
            if message:
                for handler in self.message_handlers:
                    try:
                        handler(message)
                    except Exception as e:
                        print(f"[SILIS WebEngine] Handler exception: {e}")
            super().javaScriptConsoleMessage(level, message, lineNumber, sourceID)
else:
    class SilisWebEnginePage:
        """Fallback when QtWebEngine is unavailable."""
        def __init__(self, parent=None):
            self.message_handlers = []

        def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID):
            pass


class SharedWebEngineManager:
    """
    Singleton manager providing a single, shared QWebEngineView instance
    across Silis tabs (Monaco Editor, DigitalJS Schematic Viewer, and ROHD Waveform Viewer).
    Avoids spinning up multiple QtWebEngineProcess instances, drastically reducing memory
    usage and eliminating GUI event loop stutter.
    """
    _instance = None
    _view = None
    _page = None
    _current_owner = None
    _handlers = []

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            cls._instance = SharedWebEngineManager()
        return cls._instance

    @classmethod
    def is_available(cls):
        return _WEBENGINE_AVAILABLE

    def get_view(self):
        if not _WEBENGINE_AVAILABLE:
            import sys as _sys
            print(f"[UI-TRACE] SharedWebEngineManager.get_view unavailable: {_WEBENGINE_IMPORT_ERROR}", file=_sys.stderr, flush=True)
            return None
        from PyQt6.QtGui import QGuiApplication
        app = QGuiApplication.instance()
        plat = QGuiApplication.platformName() if app else ""
        desktop_plat = plat.lower() in ("xcb", "wayland", "wayland-egl", "cocoa", "windows")
        is_offscreen = (
            os.environ.get("SILIS_HEADLESS_TEST") == "1"
            or (plat.lower() == "offscreen")
            or (not desktop_plat and os.environ.get("QT_QPA_PLATFORM") == "offscreen")
        )
        if is_offscreen:
            import sys as _sys
            print(
                f"[UI-TRACE] SharedWebEngineManager.get_view skipped (is_offscreen=True, platform={plat!r}, "
                f"SILIS_HEADLESS_TEST={os.environ.get('SILIS_HEADLESS_TEST')!r}, "
                f"QT_QPA_PLATFORM={os.environ.get('QT_QPA_PLATFORM')!r})",
                file=_sys.stderr,
                flush=True,
            )
            return None
        if self._view is None:
            try:
                self._view = QWebEngineView()
                self._page = SilisWebEnginePage(self._view)
                for h in getattr(self, '_handlers', []):
                    if h not in self._page.message_handlers:
                        self._page.message_handlers.append(h)
                self._view.setPage(self._page)
            except Exception as e:
                import sys as _sys
                print(f"[UI-TRACE] SharedWebEngineManager.get_view init failed: {e}", file=_sys.stderr, flush=True)
                self._view = None
        return self._view

    def add_console_handler(self, handler):
        if not hasattr(self, '_handlers'):
            self._handlers = []
        if handler not in self._handlers:
            self._handlers.append(handler)
        if getattr(self, '_page', None) and handler not in self._page.message_handlers:
            self._page.message_handlers.append(handler)

    def attach_to(self, target_widget, owner_id):
        """
        Attaches the single QWebEngineView into target_widget layout.
        Returns the QWebEngineView instance or None if WebEngine is unavailable.
        """
        view = self.get_view()
        if not view:
            return None

        # Detach from previous parent if any
        old_parent = view.parentWidget()
        if old_parent != target_widget:
            if old_parent and old_parent.layout():
                old_parent.layout().removeWidget(view)
            if old_parent:
                view.setParent(None)

            # Attach to target layout
            if target_widget.layout() is None:
                target_widget.setLayout(QVBoxLayout(target_widget))
                target_widget.layout().setContentsMargins(0, 0, 0, 0)

            target_widget.layout().addWidget(view)
        if not view.isVisible():
            view.show()
        self._current_owner = owner_id
        return view

    def current_owner(self):
        return self._current_owner
