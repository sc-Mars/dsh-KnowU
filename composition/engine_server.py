"""Engine HTTP server entry: the single resident memory-engine process.

Run with the portable runtime's Python: ``python -m composition.engine_server --config <app.json>``.
It composes the real facade + runtime surface (build_engine_runtime), injects the
fail-closed DSH HostOriginalReader bridge adapter, publishes engine_port after
listen, marks engine_state=running (model warmup stays truthful), and blocks
until SIGINT/SIGTERM. Nothing else starts an engine.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .app import create_app
from .errors import StartupError
from .platform import build_model_manager, build_notice_store
from .runtime import build_engine_runtime
from m4_channels_hosts.bridge import host_reader_from_data_root

_RUNTIME_RECORD_NAME = "engine-runtime.json"
_STOP_REQUEST_NAME = "engine-stop.json"
_STOP_POLL_SECONDS = 0.2


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _read_json_object(path: Path) -> dict | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _atomic_write_json(path: Path, document: dict) -> None:
    """Owner-only atomic JSON write for the engine runtime/stop control files."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(document, ensure_ascii=True, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        os.replace(temp, path)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def _remove_owned_control_file(path: Path, pid: int) -> None:
    document = _read_json_object(path)
    if document is not None and document.get("pid") == pid:
        try:
            path.unlink()
        except OSError:
            pass


def _stop_requested(path: Path, pid: int) -> bool:
    document = _read_json_object(path)
    return document is not None and document.get("pid") == pid


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m composition.engine_server",
        description="KnowU v5 engine process (loopback HTTP + MCP transport, single instance per data_root).",
    )
    parser.add_argument("--config", required=True, help="path to external app config JSON")
    parser.add_argument("--bank-id", default="main")
    args = parser.parse_args(argv)
    try:
        app = create_app(args.config)
    except StartupError as exc:
        print(json.dumps({"ok": False, "error": exc.to_dict()}, ensure_ascii=True), file=sys.stderr)
        return 2
    host_timeout_ms = app.parameters.get_int("reference.readback.host_timeout_ms")
    host_reader = host_reader_from_data_root(app.config.data_root, timeout_ms=host_timeout_ms)
    package_root = Path(__file__).resolve().parents[1]
    manifest_path = Path(
        os.environ.get("KNOWU_MODEL_MANIFEST")
        or (package_root / app.parameters.get_str("model.embedding.manifest_file"))
    )
    plugin_dir = os.environ.get("KNOWU_PLUGIN_DIR")
    install_root = Path(
        os.environ.get("KNOWU_MODEL_INSTALL_ROOT")
        or (Path(plugin_dir) / "runtime" if plugin_dir else app.config.data_root.parent / "runtime")
    )
    state_dir = install_root / ".knowu-state"
    model_manager = build_model_manager(
        app.parameters,
        manifest_path=manifest_path,
        install_root=install_root,
        state_dir=state_dir,
        notice_store=build_notice_store(state_dir),
    )
    bundle, _facade = build_engine_runtime(
        app,
        bank_id=args.bank_id,
        host_reader=host_reader,
        model_manager=model_manager,
    )
    stopping = threading.Event()
    previous_handlers = {}
    connect_dir = Path(app.config.data_root) / "connect"
    runtime_record = connect_dir / _RUNTIME_RECORD_NAME
    stop_request = connect_dir / _STOP_REQUEST_NAME
    runtime_record_written = False

    def _stop(signum: int, _frame: object) -> None:
        stopping.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous_handlers[sig] = signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass
    try:
        # A leftover stop request from an older engine pid must never stop this
        # newly started process; remove it before publishing the runtime record.
        try:
            stop_request.unlink()
        except OSError:
            pass
        app.start()
        port = bundle.start()
        _atomic_write_json(
            runtime_record,
            {
                "schema_version": 1,
                "pid": os.getpid(),
                "port": port,
                "protocol_version": 1,
                "started_at": _utc_now_iso(),
            },
        )
        runtime_record_written = True
        print(
            json.dumps({"ok": True, "port": port, "data_root": "<data_root>", "pid": os.getpid()}, ensure_ascii=True),
            flush=True,
        )
        while not stopping.is_set():
            if _stop_requested(stop_request, os.getpid()):
                stopping.set()
                break
            stopping.wait(_STOP_POLL_SECONDS)
        return 0
    except Exception as exc:  # noqa: BLE001 - structured startup failure, no stack leak
        code = getattr(exc, "code", None) or type(exc).__name__
        message = getattr(exc, "message", None) or "engine server failed to start"
        print(json.dumps({"ok": False, "error": {"code": str(code), "message": str(message)}}, ensure_ascii=True), file=sys.stderr)
        return 2
    finally:
        if runtime_record_written:
            _remove_owned_control_file(runtime_record, os.getpid())
        _remove_owned_control_file(stop_request, os.getpid())
        try:
            bundle.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            app.stop()
        except Exception:  # noqa: BLE001
            pass
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    raise SystemExit(main())
