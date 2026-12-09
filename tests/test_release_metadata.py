from __future__ import annotations

import re
import subprocess
import textwrap
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from neuralmeter import __version__

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "windows-artifacts.yml"
ISCC_PROBE_ENV = "NM_ISCC_PROBE_PATH"


def _workflow_and_iscc_probe() -> tuple[str, str]:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    match = re.search(
        r"(?ms)^ {10}\$probe = @'\n(?P<body>.*?)\n {10}'@",
        workflow,
    )
    assert match is not None, "workflow must run inline Python ISCC probe"
    return workflow, textwrap.dedent(match.group("body"))


def _run_iscc_probe(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    *,
    result: SimpleNamespace | None,
    compiler_exists: bool = True,
    compiler_env_present: bool = True,
    run_error: Exception | None = None,
) -> tuple[int, list[tuple[list[str], dict]], str, str]:
    _workflow, body = _workflow_and_iscc_probe()
    compiler = tmp_path / "ISCC.exe"
    if compiler_exists:
        compiler.write_bytes(b"non-executable test fixture")
    if compiler_env_present:
        monkeypatch.setenv(ISCC_PROBE_ENV, str(compiler))
    else:
        monkeypatch.delenv(ISCC_PROBE_ENV, raising=False)
    calls: list[tuple[list[str], dict]] = []

    def fake_run(argv: list[str], **kwargs) -> SimpleNamespace:
        calls.append((argv, kwargs))
        if run_error is not None:
            raise run_error
        assert result is not None
        return result

    monkeypatch.setattr(subprocess, "run", fake_run)
    try:
        exec(compile(body, str(WORKFLOW), "exec"), {"__name__": "__main__"})
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1
    else:
        exit_code = 0
    captured = capsys.readouterr()
    return exit_code, calls, captured.out, captured.err


def test_release_metadata_versions_match_source_and_lock() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    source_version = (ROOT / "src" / "neuralmeter" / "__init__.py").read_text(encoding="utf-8")
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    editable = next(
        package
        for package in lock["package"]
        if package["name"] == "neuralmeter" and package.get("source") == {"editable": "."}
    )
    version = project["project"]["version"]

    assert version == "0.4.5"
    assert f'__version__ = "{version}"' in source_version
    assert editable["version"] == version


RELEASE_NOTES_DIR = ROOT / "docs" / "release-notes"


def test_readme_download_links_match_package_version() -> None:
    # Bumping neuralmeter.__version__ fails here until both READMEs point at the new release:
    # direct installer URL, every download URL, the badge label and the size line.
    version = __version__
    setup = f"NeuralMeter-Setup-{version}.exe"
    url = f"https://github.com/dtdias/neural-meter/releases/download/v{version}/{setup}"
    for name in ("README.md", "README.en.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert url in text, (name, url)
        download_versions = set(re.findall(r"releases/download/v([0-9][0-9A-Za-z.\-]*)/", text))
        assert download_versions == {version}, (name, download_versions)
        assert re.search(
            rf"NeuralMeter%20{re.escape(version)}%20(para%20Windows|for%20Windows)", text
        ), name
        assert re.search(rf"{re.escape(setup)} \(≈\d+(?:[.,]\d+)? MiB\)", text), name


def test_release_notes_0_4_2_are_functional_and_complete() -> None:
    notes = (RELEASE_NOTES_DIR / "RELEASE_NOTES_0.4.2.md").read_text(encoding="utf-8")
    assert notes.startswith("# NeuralMeter 0.4.2")
    for required in (
        "NeuralMeter-Setup-0.4.2.exe",
        "NeuralMeter.exe",
        "SHA-256",
        "Instalação",
        "Requisitos",
        "30 minutos",
        "Atualizar quota do agy",
        "Quota expirada",
    ):
        assert required in notes, required
    assert "ressalva" not in notes.casefold()
    for banned in ("experimental", "beta", "prévia", "candidata", "não foi publicada"):
        assert banned not in notes.casefold(), banned


def test_release_notes_0_4_3_are_functional_and_complete() -> None:
    notes = (RELEASE_NOTES_DIR / "RELEASE_NOTES_0.4.3.md").read_text(encoding="utf-8")
    assert notes.startswith("# NeuralMeter 0.4.3")
    for required in (
        "NeuralMeter-Setup-0.4.3.exe",
        "NeuralMeter.exe",
        "SHA-256",
        "Instalação",
        "Requisitos",
        "Quotas exibidas…",
        "Exibir no painel",
        "Nenhuma fonte exibida",
        "Escolher fontes exibidas",
        "1 de 2 IAs exibidas conectadas",
        "não interrompe a leitura",
        "4,5:1",
        "segunda linha",
        "rolagem horizontal",
    ):
        assert required in notes, required
    # Functional release notes: no caveats section and no pre-release wording.
    assert "ressalva" not in notes.casefold()
    for banned in ("experimental", "beta", "prévia", "candidata", "não foi publicada"):
        assert banned not in notes.casefold(), banned


def test_release_notes_0_4_4_are_functional_and_complete() -> None:
    notes = (RELEASE_NOTES_DIR / "RELEASE_NOTES_0.4.4.md").read_text(encoding="utf-8")
    assert notes.startswith("# NeuralMeter 0.4.4")
    for required in (
        "NeuralMeter-Setup-0.4.4.exe",
        "NeuralMeter.exe",
        "SHA-256",
        "Instalação",
        "Requisitos",
        "Fonte local detectada",
        "agy.exe",
        "startup-error.log",
        "Porta local X indisponível para o Dashboard",
        "dashboard_bind",
        "tabela acessível",
        "passar o ponteiro",
    ):
        assert required in notes, required
    assert "ressalva" not in notes.casefold()
    for banned in ("experimental", "beta", "prévia", "candidata", "não foi publicada"):
        assert banned not in notes.casefold(), banned


def test_release_notes_0_4_5_are_functional_and_complete() -> None:
    notes = (RELEASE_NOTES_DIR / "RELEASE_NOTES_0.4.5.md").read_text(encoding="utf-8")
    assert notes.startswith("# NeuralMeter 0.4.5")
    for required in (
        "NeuralMeter-Setup-0.4.5.exe",
        "NeuralMeter.exe",
        "SHA-256",
        "Instalação",
        "Requisitos",
        "HUD expandido",
        "colunas dessas duas fontes",
        "sem barra de rolagem",
        "começa do topo",
        "borda direita",
    ):
        assert required in notes, required
    assert "@@" not in notes, "SHA-256 block must be filled before release"
    assert "ressalva" not in notes.casefold()
    for banned in ("experimental", "beta", "prévia", "candidata", "não foi publicada"):
        assert banned not in notes.casefold(), banned


def test_release_notes_live_in_docs_not_root() -> None:
    assert not list(ROOT.glob("RELEASE_NOTES_*.md")), (
        "release notes must live in docs/release-notes/"
    )
    for version in (
        "0.2.0",
        "0.2.1",
        "0.2.2",
        "0.3.0",
        "0.4.0",
        "0.4.1",
        "0.4.2",
        "0.4.3",
        "0.4.4",
        "0.4.5",
    ):
        assert (RELEASE_NOTES_DIR / f"RELEASE_NOTES_{version}.md").is_file(), version


def test_release_notes_0_4_1_are_functional_and_complete() -> None:
    notes = (RELEASE_NOTES_DIR / "RELEASE_NOTES_0.4.1.md").read_text(encoding="utf-8")
    assert notes.startswith("# NeuralMeter 0.4.1")
    for required in (
        "NeuralMeter-Setup-0.4.1.exe",
        "NeuralMeter.exe",
        "SHA-256",
        "Instalação",
        "Requisitos",
        "não rola mais horizontalmente",
        "leitores de tela",
        "startup-error.log",
    ):
        assert required in notes, required
    # No caveats section and no pre-release wording (explicit user requirement).
    assert "ressalva" not in notes.casefold()
    for banned in ("experimental", "beta", "prévia", "candidata", "não foi publicada"):
        assert banned not in notes.casefold(), banned


def test_release_notes_0_4_0_are_functional_and_complete() -> None:
    notes = (RELEASE_NOTES_DIR / "RELEASE_NOTES_0.4.0.md").read_text(encoding="utf-8")

    assert notes.startswith("# NeuralMeter 0.4.0")
    for required in (
        "NeuralMeter-Setup-0.4.0.exe",
        "NeuralMeter.exe",
        "SHA-256",
        "Instalação",
        "Requisitos",
        "Dashboard",
        "HUD",
    ):
        assert required in notes, required
    # Functional release notes: no status labels that would mark the build as a candidate.
    for banned in ("experimental", "beta", "prévia", "candidata", "não foi publicada"):
        assert banned not in notes.casefold(), banned


def test_windows_workflow_has_only_read_only_dev_ci_artifacts() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert re.search(
        r"(?ms)^on:\n  pull_request:\n    branches:\n      - dev\n  push:\n"
        r"    branches:\n      - dev\n$",
        workflow,
    )
    assert re.search(r"(?m)^permissions:\n  contents: read$", workflow)
    assert "runs-on: windows-2025" in workflow
    assert "pull_request_target" not in workflow
    assert not re.search(r"(?mi)^\s*(workflow_dispatch|release|tags|tag):", workflow)
    assert not re.search(
        r"(?i)secrets\.|contents:\s*write|upload-release-asset|gh release", workflow
    )
    assert not re.search(r"(?i)winget|choco|scoop|Invoke-WebRequest", workflow)

    actions = re.findall(r"(?m)^\s+uses:\s+([^\s]+)", workflow)
    assert actions == [
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951",
        "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
    ]
    assert "persist-credentials: false" in workflow
    assert "uv sync --locked" in workflow
    assert 'uv run pytest -m perf -o addopts=""' in workflow
    assert "scripts/build_exe.py --smoke" in workflow
    assert "scripts/release_smoke.py" in workflow
    assert "scripts/build_installer.py --skip-exe" in workflow

    artifact_block = workflow.split("path: |", maxsplit=1)[1].split(
        "if-no-files-found:", maxsplit=1
    )[0]
    assert [
        line.strip() for line in artifact_block.splitlines() if line.strip().startswith("dist/")
    ] == [
        "dist/NeuralMeter.exe",
        "dist/NeuralMeter-Setup-${{ steps.version.outputs.version }}.exe",
        "dist/SHA256SUMS.txt",
    ]


def test_iscc_help_probe_uses_captured_python_wrapper() -> None:
    workflow, body = _workflow_and_iscc_probe()

    assert "$probe | uv run python -" in workflow
    assert "$probeExit = $LASTEXITCODE" in workflow
    assert "if ($probeExit -ne 0) { exit $probeExit }" in workflow
    assert "$help = (& $iscc /? 2>&1 | Out-String)" not in workflow
    assert "subprocess.run(" in body
    assert "capture_output=True" in body
    assert "result.stdout" in body
    assert "result.stderr" in body


@pytest.mark.parametrize("help_exit", [0, 1])
def test_iscc_help_probe_accepts_major_6_banner_for_expected_exit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    help_exit: int,
) -> None:
    result = SimpleNamespace(
        returncode=help_exit,
        stdout="Inno Setup 6 Command-Line Compiler\n",
        stderr="Usage: iscc [options] scriptfile.iss\n",
    )

    exit_code, calls, stdout, stderr = _run_iscc_probe(monkeypatch, capsys, tmp_path, result=result)

    assert exit_code == 0
    assert stdout == f"Inno Setup 6 verified (help exit {help_exit}).\n"
    assert stderr == ""
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == [str(tmp_path / "ISCC.exe"), "/?"]
    assert kwargs == {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 15,
        "check": False,
    }


@pytest.mark.parametrize(
    "banner",
    [
        "Inno Setup 7 Command-Line Compiler\n",
        "Inno Setup 60 Command-Line Compiler\n",
        "Inno Setup command-line compiler\n",
    ],
)
def test_iscc_help_probe_rejects_invalid_major_banner(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    banner: str,
) -> None:
    result = SimpleNamespace(returncode=1, stdout=banner, stderr="usage\n")

    exit_code, calls, stdout, stderr = _run_iscc_probe(monkeypatch, capsys, tmp_path, result=result)

    assert exit_code == 4
    assert "ISCC major version 6 not verified" in stdout
    assert stderr == ""
    assert len(calls) == 1


def test_iscc_help_probe_rejects_unexpected_exit_despite_major_6_banner(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    result = SimpleNamespace(
        returncode=2,
        stdout="Inno Setup 6 Command-Line Compiler\n",
        stderr="compiler error\n",
    )

    exit_code, calls, stdout, stderr = _run_iscc_probe(monkeypatch, capsys, tmp_path, result=result)

    assert exit_code == 3
    assert "unexpected exit 2" in stdout
    assert stderr == ""
    assert len(calls) == 1


@pytest.mark.parametrize(
    "run_error",
    [
        OSError("compiler launch failed"),
        subprocess.TimeoutExpired(["ISCC.exe", "/?"], timeout=15),
    ],
    ids=["launch-error", "timeout"],
)
def test_iscc_help_probe_fails_closed_on_subprocess_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    run_error: Exception,
) -> None:
    exit_code, calls, stdout, stderr = _run_iscc_probe(
        monkeypatch, capsys, tmp_path, result=None, run_error=run_error
    )

    assert exit_code == 2
    assert "ISCC help query failed" in stdout
    assert stderr == ""
    assert len(calls) == 1


@pytest.mark.parametrize("compiler_env_present", [False, True])
def test_iscc_help_probe_fails_closed_when_compiler_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    compiler_env_present: bool,
) -> None:
    exit_code, calls, stdout, stderr = _run_iscc_probe(
        monkeypatch,
        capsys,
        tmp_path,
        result=None,
        compiler_exists=False,
        compiler_env_present=compiler_env_present,
    )

    assert exit_code == 2
    assert "ISCC missing" in stdout
    assert stderr == ""
    assert calls == []
