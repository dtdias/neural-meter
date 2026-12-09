<p align="center">
  <img src="docs/assets/hero-pt.png" alt="NeuralMeter: uso e quotas do Claude Code, Codex CLI e Antigravity no Windows" width="100%">
</p>

<p align="center">
  <a href="https://github.com/dtdias/neural-meter/releases/download/v0.4.5/NeuralMeter-Setup-0.4.5.exe"><img alt="Baixar NeuralMeter 0.4.5 para Windows" src="https://img.shields.io/badge/Baixar%20NeuralMeter%200.4.5%20para%20Windows-0078D4?style=for-the-badge&logo=windows&logoColor=white"></a>
</p>

<p align="center"><sub>Instalador por usuário · Windows 11 x64 · NeuralMeter-Setup-0.4.5.exe (≈48 MiB) · portátil: <a href="https://github.com/dtdias/neural-meter/releases/download/v0.4.5/NeuralMeter.exe">NeuralMeter.exe</a> · <a href="https://github.com/dtdias/neural-meter/releases/latest">outras opções e SHA-256</a></sub></p>

<p align="center">
  <a href="https://github.com/dtdias/neural-meter/releases/latest"><img alt="Última release" src="https://img.shields.io/github/v/release/dtdias/neural-meter?label=release&color=22c55e"></a>
  <a href="https://github.com/dtdias/neural-meter/releases"><img alt="Downloads" src="https://img.shields.io/github/downloads/dtdias/neural-meter/total?color=38bdf8"></a>
  <a href="LICENSE"><img alt="Licença MIT" src="https://img.shields.io/badge/licen%C3%A7a-MIT-3b82f6"></a>
  <img alt="Windows 11 64 bits" src="https://img.shields.io/badge/Windows-11%20x64-0078D4">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB">
</p>

<p align="center"><b>Português</b> · <a href="README.en.md">English</a></p>

<p align="center">
  <a href="https://github.com/dtdias/neural-meter/releases/download/v0.4.5/NeuralMeter-Setup-0.4.5.exe"><b>Download</b></a> ·
  <a href="#recursos">Recursos</a> ·
  <a href="#privacidade">Privacidade</a> ·
  <a href="#desenvolvimento">Desenvolvimento</a>
</p>

Acompanhe o uso e as quotas do **Claude Code**, do **Codex CLI** e do **Antigravity** em um painel local e em um HUD sempre visível. O NeuralMeter não envia prompts, não inicia inferência e só lê uma fonte depois que você a autoriza.

## Recursos

| | |
|---|---|
| 📊 **Dashboard local** | KPIs, séries de 30 dias por modelo, participação por modelo e tokens por hora. |
| 🎛️ **HUD e bandeja** | Cartões translúcidos com anéis de quota, nos modos expandido e compacto. |
| 🔐 **Consentimento por fonte** | Cada fonte é autorizada separadamente. Revogar limpa somente os dados daquela fonte. |
| 👁️ **Fontes exibidas** | Escolha quais fontes aparecem no HUD e no Dashboard. Ocultar não desconecta nem interrompe a leitura. |
| 🧭 **Origem explícita** | Quota oficial quando o provedor informa. Dado ausente aparece como indisponível, nunca como `0%`. |
| 🎨 **Três temas** | Grafite, Claro e Aurora. Os anéis mudam de cor por nível de uso. |
| 🏠 **Somente local** | Interface HTTP em `127.0.0.1`, banco SQLite local e nenhum backend na nuvem. |

## Capturas

| Dashboard · tema Grafite | Dashboard · tema Claro |
|---|---|
| <img src="docs/images/dashboard-dark.png" alt="Dashboard em tema Grafite com KPIs e gráficos"> | <img src="docs/images/dashboard-light.png" alt="Dashboard em tema Claro com KPIs e gráficos"> |

| HUD expandido | HUD compacto |
|---|---|
| <img src="docs/images/hud-expanded.png" alt="HUD expandido com quotas do Claude Code e do Codex CLI"> | <img src="docs/images/hud-compact.png" alt="HUD compacto com quotas"> |

<sub>Capturas feitas com dados sintéticos, sem dados pessoais nem contas reais.</sub>

## Instalação

Baixe os arquivos na [página da última release](https://github.com/dtdias/neural-meter/releases/latest):

- **[`NeuralMeter-Setup-0.4.5.exe`](https://github.com/dtdias/neural-meter/releases/download/v0.4.5/NeuralMeter-Setup-0.4.5.exe)**: instalador por usuário, sem administrador, em `%LOCALAPPDATA%\Programs\NeuralMeter`. O atalho na área de trabalho e a inicialização com o Windows são opcionais e vêm desmarcados.
- **`NeuralMeter.exe`**: executável portátil, sem instalação.

Confira a integridade com o SHA-256 publicado nas [notas da release](docs/release-notes/RELEASE_NOTES_0.4.5.md#verificação-de-integridade):

```powershell
Get-FileHash -Algorithm SHA256 .\NeuralMeter-Setup-0.4.5.exe
```

**Requisitos**

- Windows 11 de 64 bits.
- Para cada fonte, o Claude Code, o Codex CLI ou o Antigravity instalado e autenticado fora do NeuralMeter. O NeuralMeter não instala nem autentica essas CLIs.
- Navegador padrão, para abrir o Dashboard.

Para desinstalar, use Configurações → Aplicativos → NeuralMeter. Os dados em `%LOCALAPPDATA%\NeuralMeter` permanecem até você removê-los.

## Primeiros passos

1. Abra o NeuralMeter pelo menu Iniciar ou por `NeuralMeter.exe`. O HUD e o Dashboard iniciam juntos. O Dashboard abre em `http://127.0.0.1:8766`.
2. Em **Conexões**, autorize cada fonte separadamente. Detectar uma CLI instalada não autoriza nenhuma leitura.
3. Escolha o tema e o período. O tema é só preferência visual e não habilita coleta.

| Opção | Efeito |
|---|---|
| `--no-browser` | Não abre o navegador. HUD e Dashboard continuam ativos. |
| `--port 0` | Escolhe uma porta livre automaticamente. |
| `--port PORTA` | Usa outra porta local (padrão `8766`). |

## Fontes suportadas

| Fonte | Quota | Histórico local (opt-in) | Requisito |
|---|---|---|---|
| **Claude Code** | Janelas oficiais de 5 horas e 7 dias, pela sessão OAuth local já existente. | Contadores de uso por modelo. Texto das conversas não é armazenado nem exibido. | Claude Code instalado e autenticado. |
| **Codex CLI** | Janelas oficiais pelo app-server, somente leitura. | Contadores de uso por modelo. | Codex CLI instalado e autenticado. |
| **Antigravity** | Quota informada pelo serviço do Antigravity, consultada por `agy usage --json` somente depois que você conecta ou atualiza explicitamente. Sem resposta compatível, o estado aparece como indisponível. | Estimativa a partir de caracteres, marcada com `~`, em layouts de histórico permitidos. | Antigravity CLI instalado. |

Não são fontes suportadas: Gemini CLI standalone e ChatGPT Web.

## Como funciona

```mermaid
flowchart LR
  A[Claude Code] --> S
  B[Codex CLI] --> S
  C[Antigravity CLI] --> S
  S[Serviço local<br/>consentimento por fonte] --> D[Dashboard HTTP<br/>127.0.0.1]
  S --> H[HUD e bandeja<br/>mesmo processo]
  D --> N[Navegador]
```

Um único serviço local lê somente as fontes autorizadas. O Dashboard e o HUD usam o mesmo estado de fontes e de consentimentos.

## Privacidade

- A interface HTTP escuta somente em `127.0.0.1`. Não há acesso pela rede local.
- Nenhum prompt é enviado e nenhuma inferência é iniciada.
- Consultas de quota acontecem somente depois de consentimento explícito, guardado por fonte.
- Credenciais, identidade bruta e texto das conversas não são gravados em configurações, HUD ou SQLite.
- Após uma falha de inicialização, o NeuralMeter grava localmente um `startup-error.log` com o rastro do erro.
- O NeuralMeter não faz login, não renova tokens, não altera arquivos de configuração das CLIs e não varre portas.
- Os seus dados ficam em `%LOCALAPPDATA%\NeuralMeter`.

## Desenvolvimento

Requisitos: Windows, Python 3.12 ou superior e [`uv`](https://docs.astral.sh/uv/).

```powershell
uv sync
uv run neuralmeter
uv run pytest
uv run ruff check .
uv run python scripts/build_exe.py --smoke
uv run python scripts/build_installer.py
```

<details>
<summary>Verificações adicionais</summary>

```powershell
uv run neuralmeter --self-test
uv run ruff format --check .
uv run python scripts/perf_web_check.py --json
uv run --with playwright python scripts/browser_e2e.py
```

- `perf_web_check.py` mede CPU, memória e latência HTTP em loopback. Não mede latência de provedor nem renderização de navegador.
- `browser_e2e.py` usa o Chromium headless empacotado do Playwright e fixtures sintéticas temporárias, sem perfil de navegador pessoal nem provedor real.
- `build_installer.py` gera somente o Setup. Sem o Inno Setup instalado, o script termina com código 2 e mostra como instalá-lo.

</details>

## Estrutura do projeto

| Caminho | Conteúdo |
|---|---|
| `src/neuralmeter/` | Núcleo, leitores das fontes, serviço local (`web.py`) e HUD/bandeja (`ui/`). |
| `src/neuralmeter/web_assets/` | Dashboard: HTML, CSS e módulos ES empacotados localmente. |
| `packaging/` | Especificação do PyInstaller e script do Inno Setup. |
| `scripts/` | Builds, E2E, performance e smoke de release. |
| `tests/` | Suíte pytest. |
| `docs/` | Notas de release, imagens e heróis do README. |
| `assets/` | Logo fonte e fontes VectorCraft do hero. |

Documentação de projeto: [`prd.md`](prd.md) (requisitos), [`progress.md`](progress.md) (progresso) e [`AGENTS.md`](AGENTS.md) (instruções de desenvolvimento).

## Licença

Distribuído sob a [licença MIT](LICENSE).
