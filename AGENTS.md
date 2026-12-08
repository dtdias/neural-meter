# AGENTS.md — NeuralMeter

## Escopo de produto vigente (2026-12-02)
- Execução normal abre Dashboard local em navegador e HUD/tray simultaneamente. Ambos usam um único `LocalSourceService`: Dashboard por HTTP em `127.0.0.1`; HUD por adaptador em processo sobre snapshot sanitizado. Sem coletores, monitores de identidade ou fontes de quota duplicados.
- Fontes públicas: Claude Code, Codex CLI e conexão única Antigravity. Adapters locais Antigravity mantêm capacidades internas distintas; histórico local opcional permanece opt-in separado, nested em Conexões. UI principal não expõe modalidade IDE/CLI como conexões separadas. Sem extensão/MV3/WebSocket, coleta de conversas/browser ou bind LAN; release notes antigas são histórico e não devem ser reescritas.
- Ambas as interfaces mostram o mesmo estado de fontes e consentimentos. Descoberta local não autoriza coleta. Consentimento explícito opt-in persiste por fonte. Preferências visuais e abertura/visibilidade de interface não habilitam coleta.
- Proibidos: prompt/inferência, login/refresh, browser endpoints, setup automático, edição de config/transcripts de provider, varredura de portas e encerramento de processos do usuário. App persiste somente próprio consentimento opt-in e preferências visuais, preservando demais settings.
- Auth, instalação, consentimento e disponibilidade de quota são estados distintos. Startup restaura somente opt-ins persistidos `True` literal sem regravar settings; opt-ins falsos/inválidos nunca sondam identidade nem readers. Refresh respeita intervalo mínimo por fonte e `Retry-After`; recusa distingue cooldown de falta de opt-in. TTL, falha, troca de identidade e desconexão limpam todos os campos públicos de quota/uso. Ausência permanece unknown; `0%` exige zero explícito, observação fresca e reset ausente/nulo.
- SQLite/settings existentes preservados. Startup não aplica purge/retention destrutiva. Interface HTTP local não é collector browser. Installer produz somente NeuralMeter Setup.
- Testes legados de coleta browser/extensão são N/A por feature removida; E2E da UI web local, testes Qt do HUD e gates do runtime combinado são aplicáveis.

## Regras obrigatórias de sessão
- **Caveman ultra obrigatório**: toda resposta em modo `/caveman ultra`. Exceções: código, commits, PRs, avisos de segurança/ações irreversíveis (escrever normal).
- **Graphify obrigatório**: antes de responder qualquer pergunta sobre arquitetura/código ou antes de editar, consultar o grafo: `graphify query "<pergunta>"` (também `graphify explain "X"`, `graphify path "A" "B"`).
  - Se `graphify-out/graph.json` não existir e já houver código: construir com `/graphify .` (skill graphify).
  - Após mudanças de código: `graphify update .` (sem LLM; `--force` se removeu código).
- **Headroom obrigatório**: saída grande (>~4 KB: logs, testes, build, grep, JSON, diffs) passa por `headroom_compress` (via `execute`) antes de entrar no contexto. `headroom_retrieve <hash>` em vez de re-rodar comando. Arquivo a editar / bytes exatos: ler direto.

## Loop autônomo Planner → Builder → Supervisor
- Principal: `planner` (`openai/gpt-6.1-sol#max`), recebe tarefas, lê `progress.md`, consulta Graphify, planeja e altera somente `progress.md`.
- Implementador: `builder-luna` (`openai/gpt-6-luna#max`), executa etapas, delega workers quando útil, roda gates pesados e envia diff/evidências ao Supervisor.
- Revisor: `supervisor-terra` (`openai/gpt-6-luna#max`), somente leitura; compara plano/diff, verifica evidências e executa os testes definidos. Retorna veredito ao Builder.
- Iniciar execução autônoma com `/autonomo` ou `/loop`; nova sessão usa `default_agent` = `planner`. Builder corrige reprovações e solicita nova auditoria; Planner inicia etapa seguinte após aprovação. Repetir até `PROJETO_COMPLETO` ou `BLOQUEADO_TOTAL`; 3 falhas seguidas na mesma etapa também param.
- Config em `opencode.jsonc` + `.opencode/agents/` + `.opencode/commands/`; locais, ignorados pelo git. `autopilot` permanece compatibilidade sob demanda e delega ao `planner`.
- Todos agentes/subagentes: português ultracave, Headroom para saídas grandes, RTK para comandos suportados, Graphify antes de análise/edição de código e `graphify update .` após mudanças de código.
- **Sem perguntas ao usuário** (`question` negado). Toda decisão em aberto é do planner e vai para "Decisões" do `progress.md`; dependência externa faltando = `PREMISSA` explícita + adaptador substituível, não bloqueio.
- Cada tarefa usa branch GitHub `feat/<funções>` própria baseada em `dev`. Fase de implementação fica sem commit/push/PR/merge até auditoria explícita aprovada. Após aprovação, Conventional Commit → push → PR base `dev` → merge conforme proteções → atualizar `dev`. Ao concluir o projeto inteiro, parar e aguardar aprovação explícita do usuário; somente então abrir PR `dev` → `main` e fazer merge se aprovações exigidas forem satisfeitas. Aprovação do Supervisor não substitui aprovação do usuário para `main`. Sem force ou `git add -f`.
- **Nunca entram em commit**: `graphify-out/`, `opencode.json(c)`, `.opencode/` (já no `.gitignore`). Conferir `git diff --cached --name-only` antes de commitar. Entram: `AGENTS.md`, `prd.md`, `progress.md`, `.gitignore` (1ª etapa os commita).
- Remote `origin` = `github.com/dtdias/neural-meter`; branches `main` e `dev` existem; `gh` autenticado.

## Objetivo e progresso
- `prd.md` = fonte de requisitos; seção 0 local-web/CLI-source vigente supersede requisitos browser históricos. Alterações de escopo exigem pedido do usuário.
- `progress.md` = estado de execução. Ao concluir etapa: marcar `[x]`, data (AAAA-MM-DD) e nota curta (arquivos/decisões). Etapa iniciada: `[~]`. Nova decisão técnica → seção "Decisões". Ler `progress.md` no início de toda sessão para saber a próxima etapa.

## Stack (decisão vigente: Dashboard + HUD locais; fontes CLI-only e IDE experimental)
- Python: `python` no PATH é **3.15.2** (PySide6 pode não ter wheel). Usar sempre `uv` (0.11.32) com `.python-version` = 3.13: `uv run ...`, `uv add ...`. Node 26 / npm 11 disponíveis.
- App: Python 3.12+, Dashboard HTTP loopback e HUD/tray PySide6 no mesmo processo; HTML/CSS/ES modules empacotados localmente. Um único serviço é dono dos coletores read-only opt-in em background. SQLite/settings legados preservados; build `.exe` via PyInstaller ou Nuitka.

## Comandos
- Instalar deps: `uv sync`
- Rodar app: `uv run neuralmeter`
- Testes: `uv run pytest`
- 1 teste: `uv run pytest tests/test_config.py::<nome> -q`
- Lint: `uv run ruff check .`
- Format: `uv run ruff format .`
- `uv run neuralmeter [--port PORT] [--no-browser]` abre Dashboard e HUD (padrão Dashboard `127.0.0.1:8766`); `--no-browser` não desliga HUD/servidor; `--port 0` escolhe porta efêmera. `--server-only` legado retorna exit 2, sem bind/socket.
- Desempenho deve medir runtime combinado e separar limites HTTP/Qt; não prova quota real nem renderização. `uv run python scripts/perf_web_check.py [--json]`; `uv run python scripts/perf_check.py [--json]` requer harness do runtime combinado.
- E2E da UI local: `uv run --with playwright python scripts/browser_e2e.py`; fixtures sintéticas isoladas, Chromium empacotado do Playwright headless (não o Chrome do sistema; `NM_E2E_CHANNEL=chrome` só para comparação, pois o Chrome do sistema recebe injeção de extensão externa), 18 capturas com CSS `zoom` real 1/1.5/2 e DPR separado. CSS zoom não comprova zoom da toolbar nem DPI físico; relatório deve declarar limite.
- Gerar ícones (PNG/ICO a partir de assets/logo.svg): `uv run python scripts/build_icons.py`
- Build exe: `uv run python scripts/build_exe.py --smoke` (gera `dist/NeuralMeter.exe`; `--self-test` = smoke sem UI)
- Build installer: `uv run python scripts/build_installer.py [--skip-exe]` (gera somente `dist/NeuralMeter-Setup-<v>.exe`; ISCC ausente → exit 2 e dica winget)
- Console Windows: se `—` falhar na saída, definir `$env:PYTHONIOENCODING="utf-8"`.

## Restrições do produto que agentes erram
- Claude quota: session OAuth local existente; allowlisted GET quota; sem login/refresh. Codex: official app-server read-only com `refreshToken:false`; sem raw auth JSON. Antigravity quota usa adapter local autorizado, sem port scan. `agy usage --json` executa somente após ação explícita de conectar/atualizar, com executável absoluto e argv allowlisted; nunca em startup, guia, discovery ou polling. Segurança da CLI contra OAuth refresh/escrita de configuração interna não comprovada; não alegar operação read-only do provider. Saída bruta fica somente em memória e nunca persiste. Guias manuais usam HTTPS oficial; abrir guia não concede consentimento. Histórico local Antigravity permanece opt-in separado, limitado a transcript roots/layouts allowlisted, sem salvar conteúdo.
- Dados locais. Nunca persistir tokens, snapshots de quota ou identidade bruta. Preservar banco/settings legados; não rodar retenção destrutiva na inicialização CLI-only.
- Collector workers devem permanecer generation-fenced, owned até finalização, no máximo um ativo por fonte e todos parados/joined no shutdown. Não matar processo de CLI/IDE do usuário.
- Metas de performance se reportam com medida real e escopo; HTTP loopback não prova latência provider nem renderização de navegador.

## Design e assets (MCP via `execute`)
- **aicanvas** = inspiração visual do HUD/tray; traduzir referências React/shadcn para PySide6/QSS, sem instalar shadcn neste projeto.
- **vectorcraft** = assets de logo, HUD, tray e executável; exportar SVG/PNG e `.ico` local. Nenhum asset de extensão.

## Ambiente
- Windows + PowerShell. `.gitattributes` normaliza LF (`text=auto`).
