import sys

from neuralmeter import __version__


def main(argv: list[str] | None = None) -> int:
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
    try:
        from neuralmeter.config import get_data_dir
        from neuralmeter.web import LocalDashboard, LocalSourceService

        service = LocalSourceService(get_data_dir())
    except OSError:
        print("Serviço local indisponível; verifique acesso às fontes autorizadas.")
        return 2
    try:
        try:
            dashboard = LocalDashboard(port=port, service=service, owns_service=False)
        except OSError:
            print(f"Porta local indisponível ({port}); escolha --port PORT ou --port 0.")
            return 2
        dashboard.start(open_browser="--no-browser" not in argv)
        print(f"Dashboard local: {dashboard.url}")
        from neuralmeter.ui.app import run_app

        return run_app(argv, source_service=service, dashboard=dashboard)
    except KeyboardInterrupt:
        return 0
    finally:
        if "dashboard" in locals():
            dashboard.close()
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())
