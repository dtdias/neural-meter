import os
import sys
from pathlib import Path

from neuralmeter import __version__


def main(argv: list[str] | None = None) -> int:
    """Entry point. Any uncaught failure is recorded in the local startup log before exit 1.

    The windowed executable has no console, so without this record a failure before the Qt
    event loop would exit with no evidence at all.
    """
    try:
        return _main(argv)
    except Exception as exc:  # noqa: BLE001 - diagnostics boundary; re-reported as exit 1
        _record_startup_failure(exc)
        return 1


def _record_startup_failure(exc: BaseException) -> None:
    """Write the sanitized failure to the data dir; fall back to %TEMP% if the data dir fails."""
    from neuralmeter import startup_log

    try:
        from neuralmeter.config import get_data_dir

        data_dir = get_data_dir()
    except Exception:
        data_dir = Path(os.environ.get("TEMP", ".")) / "neuralmeter-startup"
    startup_log.record_failure(data_dir, exc)


def _record_bind_failure(port: int, exc: OSError) -> None:
    """Busy port: an explicit local message in startup-error.log (phase dashboard_bind)."""
    detail = exc.strerror or type(exc).__name__
    _record_startup_failure(OSError(f"Porta local {port} indisponível para o Dashboard: {detail}"))


def _main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--self-test" in argv:
        from pathlib import Path

        from neuralmeter.selftest import run_self_test

        out = None
        if "--self-test-out" in argv:
            idx = argv.index("--self-test-out")
            if idx + 1 < len(argv):
                out = Path(argv[idx + 1])
        return run_self_test(out)
    if "--server-only" in argv:
        print("--server-only removido: NeuralMeter agora conecta somente fontes CLI via interface.")
        return 2
    if "--help" in argv or "-h" in argv:
        print(
            "Uso: neuralmeter [--port PORT] [--no-browser]\n"
            "Inicia HUD e dashboard local em 127.0.0.1:8766."
        )
        return 0
    if sys.stdout is not None:
        print(f"NeuralMeter {__version__} - HUD + dashboard local")

    port = 8766
    if "--port" in argv:
        index = argv.index("--port")
        try:
            port = int(argv[index + 1])
        except (IndexError, ValueError):
            print("--port exige inteiro entre 0 e 65535.")
            return 2
        if not 0 <= port <= 65535:
            print("--port exige inteiro entre 0 e 65535.")
            return 2
    from neuralmeter import startup_log

    startup_log.set_phase("data_dir")
    try:
        from neuralmeter.config import get_data_dir
        from neuralmeter.web import LocalDashboard, LocalSourceService

        startup_log.install(get_data_dir())
        startup_log.set_phase("source_service")
        service = LocalSourceService(get_data_dir())
    except OSError as exc:
        _record_startup_failure(exc)
        print("Serviço local indisponível; verifique acesso às fontes autorizadas.")
        return 2
    try:
        try:
            startup_log.set_phase("dashboard_bind")
            dashboard = LocalDashboard(port=port, service=service, owns_service=False)
        except OSError as exc:
            _record_bind_failure(port, exc)
            print(f"Porta local indisponível ({port}); escolha --port PORT ou --port 0.")
            return 2
        startup_log.set_phase("dashboard_start")
        dashboard.start(open_browser="--no-browser" not in argv)
        print(f"Dashboard local: {dashboard.url}")
        from neuralmeter.ui.app import run_app

        startup_log.set_phase("qt_app")
        return run_app(argv, source_service=service, dashboard=dashboard)
    except KeyboardInterrupt:
        return 0
    finally:
        if "dashboard" in locals():
            dashboard.close()
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())
