"""User-facing model download controls over ModelManager progress, retry and preferences."""

from __future__ import annotations

from typing import Any


class ModelControls:
    """Expose progress, manual retry, auto-download preference and the first-run notice.

    Construction happens at engine startup: ``show_network_exception_notice()``
    marks the first-run notice as shown (persisted once via NoticeStore) and its
    text stays pending until the first ``memory_status`` call consumes it.
    """

    def __init__(self, manager: Any, *, announce_first_run: bool = True) -> None:
        self._manager = manager
        self._pending_notice: dict[str, Any] | None = None
        if announce_first_run:
            show = getattr(manager, "show_network_exception_notice", None)
            if callable(show):
                result = show()
                if getattr(result, "first_time", None):
                    self._pending_notice = {
                        "notice_id": str(getattr(result, "notice_id", "")),
                        "first_time": True,
                        "text": str(getattr(result, "text", "")),
                    }

    @property
    def manager(self) -> Any:
        return self._manager

    def progress(self) -> dict[str, Any]:
        payload = self._manager.download_progress()
        return dict(payload) if isinstance(payload, dict) else {}

    def _notice_view(self) -> dict[str, Any]:
        notice = self._manager.network_exception_notice(mark_shown=False)
        return {
            "notice_id": str(getattr(notice, "notice_id", "")),
            "first_time": self._pending_notice is not None,
            "text": str(getattr(notice, "text", "")),
        }

    def status(self) -> dict[str, Any]:
        """Read-only view for the CLI/status entry: progress + preference + notice text."""

        return {
            "model": self.progress(),
            "auto_download": bool(self._manager.auto_download_enabled),
            "network_notice": self._notice_view(),
        }

    def memory_status_fields(self) -> dict[str, Any]:
        """Additive memory_status fields; first-run notice text is delivered once."""

        fields: dict[str, Any] = {"model": self.progress()}
        notice = self._pending_notice
        if notice is not None:
            fields["network_notice"] = notice
            self._pending_notice = None
        return fields

    def retry(self) -> dict[str, Any]:
        """Manual download/retry (allowed even when automatic download is off)."""

        self._manager.retry()
        return {
            "model": self.progress(),
            "auto_download": bool(self._manager.auto_download_enabled),
        }

    def set_auto_download(self, enabled: bool) -> dict[str, Any]:
        """Persist the auto-download preference; disabling affects only future automatic runs."""

        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        self._manager.set_auto_download(enabled)
        return {
            "model": self.progress(),
            "auto_download": bool(self._manager.auto_download_enabled),
        }
