# Documento de Requisitos de Produto (PRD) — NeuralMeter local UI

**Produto:** NeuralMeter  
**Plataforma:** Windows, Dashboard web local e HUD/tray PySide6
**Versão:** 0.2.x (CLI-only transition)
**Status:** Especificação vigente: seção 0; seções anteriores preservadas como histórico, não normativas.

---

## 0. Escopo vigente — 2026-12-05

Execução normal abre Dashboard em navegador local e HUD/tray simultaneamente. Dashboard servido exclusivamente em `127.0.0.1` (porta configurável; `--port 0` escolhe porta efêmera); `--no-browser` suprime apenas abertura automática do navegador. HUD recebe snapshot sanitizado por adaptador em processo. As duas interfaces compartilham único `LocalSourceService`, fonte de estado, consentimentos, workers, monitores de identidade, cooldowns e comandos; não criam coletores paralelos. Botão do HUD, menu de Conexões e menu de contexto da bandeja reutilizam URL do Dashboard existente.

- Dashboard responsivo e HUD compacto/expandido mostram projeções do mesmo snapshot público sanitizado. Dashboard seleciona histórico local por período; HUD mostra três cards de IA, barras de quota consentida e status curto, sem despejar histórico nos cards.
- Antigravity aparece como conexão lógica única; um worker executa adapters internos sequencialmente e escolhe apenas capacidade autorizada. Estado de instalação, autenticação, consentimento, quota e histórico permanece distinto. `antigravity_auto_enabled` controla autorização unificada: valor ausente preserva opt-ins legados literais sem regravar settings; somente `True` literal habilita seleção nova; falso ou inválido bloqueia coleta de quota nova. Opt-in legado `antigravity_enabled is True` autoriza somente adapter IDE, nunca `agy usage`. Histórico local exige `antigravity_cli_usage_enabled is True` separadamente e permanece independente do consentimento de quota; conexão unificada nunca concede opt-in de histórico. Histórico não conta como IA conectada nem quota.
- Descoberta é local, read-only e não autoriza coleta. Consentimento opt-in persiste por fonte; preferências de exibição são independentes e preservadas.
- Startup restaura somente consentimentos persistidos como `True` literal, inicia workers autorizados sem regravar settings e mantém fontes desativadas sem probes de identidade/leitura. Refresh simultâneo nas duas interfaces obedece intervalo mínimo normal por fonte e `Retry-After`; API/UI diferenciam cooldown de ausência de opt-in e não duplicam fetches.
- Quota somente por consulta autorizada. Claude Code usa sessão OAuth existente; Codex usa app-server oficial com refresh desabilitado. Históricos locais usam opt-ins separados de quota, contadores/metadados allowlisted e layouts JSONL conhecidos; não consultam auth nem decodificam prompts, respostas ou ferramentas. Antigravity usa conexão única e adapters locais sequenciais. `agy usage --json` roda somente após ação explícita de conectar/atualizar e opt-in unificado literal `True`, com executável absoluto e argv fixo; nunca no startup, guia, descoberta ou polling automático. Parser aceita apenas schema observado e sanitiza stdout/stderr em memória, sem persistir payload bruto. Após tentativa de execução, erro ou resposta desconhecida não aciona fallback IDE; fallback permitido somente quando ausência da CLI ou versão incompatível forem comprovadas antes da consulta. `Retry-After` só altera cooldown quando valor typed válido estiver disponível; intervalo mínimo por fonte permanece. A CLI pode atualizar auth/config internamente; segurança contra OAuth refresh/escritas não comprovada e não declarada como read-only. Histórico Antigravity exige consentimento separado, nested no card único “Antigravity”, e não representa quota. Guias Claude Code, Codex CLI e Antigravity usam links HTTPS oficiais e passos manuais; não instalam, autenticam, enviam prompt ou configuram hooks. Sem login, refresh solicitado pelo NeuralMeter, inferência, coleta browser, varredura de portas, edição de settings/transcripts/config de provider ou persistência de credenciais, identidade, conteúdo, caminhos e snapshots.
- HUD compacto e expandido mostram duas barras por IA. Claude e Codex identificam 5h/7d somente por janelas conhecidas; Antigravity usa duração/tipo efetivamente recebido e usa “Janela não informada” sem dado. Valores ausentes, inválidos, expirados ou sem reset futuro permanecem desconhecidos, com track neutro, sem barra falsa de zero. Percentual observado `0%` continua distinguível de ausência. Texto de status usa altura calculada pelo conteúdo; detalhes ficam nas linhas de quota e tooltips.
- Limite/reset ausente, expirado ou incompatível permanece desconhecido; nunca exibir `0%` como substituto. Exceção: zero explicitamente observado pode aparecer como `0%` sem reset apenas quando reset está ausente/nulo e observação está fresca dentro do TTL; reset inválido/expirado ou observação velha permanece desconhecido. Parsing preserva precisão literal JSON até validar faixa e zero exato; conversão não finita, ambígua ou que underflow para zero permanece desconhecida. Claude deduplica snapshots por request/message/replay IDs e separa entrada, cache-read, cache-create e saída. Codex converte snapshots cumulativos em deltas; cache e reasoning permanecem subconjuntos e resets ambíguos tornam cobertura parcial. Valores derivados de caracteres mostram `~`; histórico incompleto é marcado parcial.
- TTL, falha, troca de identidade e desconexão limpam todos os campos públicos de quota/uso, incluindo modelos, períodos e totais; totals desconhecidos são `null`, não `0`. Dados privados permanecem apenas em memória efêmera para fencing/backoff e nunca entram na API.
- Dados SQLite e configurações existentes permanecem intactos na migração; nenhum purge/migração destrutiva por remoção de browser. Retenção histórica não é aplicada automaticamente nesta inicialização CLI-only.
- Fechar aba ou ocultar/reabrir HUD não encerra serviço nem muda opt-ins. Sair pela tray ou ação explícita do Dashboard encerra dono comum de forma idempotente, fecha HTTP e faz join de workers/monitores. Falha parcial de startup limpa apenas recursos próprios; nunca mata processos do usuário nem varre portas.
- Build/installer entregam somente app/Setup. Testes de coleta browser/extensão são N/A por feature removida, não gates aprovados. Testes Qt do HUD e E2E da UI local permanecem gates aplicáveis.
- Perf mede processo combinado e separa latências Qt/HTTP; não prova quota real, renderização nem DPI físico. E2E real-browser da UI local registra CSS zoom real (distinto de toolbar zoom/DPI), viewport/DPR e screenshots. Testes legados de coleta browser/extensão permanecem N/A.

As seções 1 em diante documentam versões históricas. Em caso de divergência, seção 0 prevalece; não implementar requisitos de coleta Web legados.

---

## 1. Visão Geral e Objetivos

O **NeuralMeter** é um utilitário desktop leve para Windows que monitora, em tempo real e sem consumo de tokens, os limites de uso de **5 horas** e **semanais** do Claude (`claude.ai`) e do ChatGPT (`chatgpt.com`) diretamente a partir da sessão ativa do navegador do usuário.

Gemini Web (`gemini.google.com`) entra como provedor **experimental** conforme RF05: só contagens locais de envios e tokens aproximados; quota/reset oficiais permanecem desconhecidos até validação própria.

### 1.1. Problema
Usuários dos planos web (Claude Pro/Max/Team e ChatGPT Plus/Pro/Team) sofrem com a falta de visibilidade clara sobre quantas interações ou volume de contexto restam antes de atingirem o bloqueio temporário de uso (rate limit). Além disso, consultar a IA via API ou enviar mensagens de teste consome a própria franquia que o usuário deseja economizar.

### 1.2. Objetivos Principais
* **Consumo Zero de Tokens:** Toda coleta de dados deve ocorrer de forma 100% passiva, interceptando metadados do tráfego de rede existente na aba do navegador e lendo endpoints internos de configuração que não acionam inferência de modelos.
* **Visibilidade Sempre Ativa (HUD):** Fornecer uma janela flutuante compacta (*Always-on-Top*) no Windows, integrada à bandeja do sistema (*System Tray*).
* **Unificação Multi-IA:** Exibir lado a lado, em um único painel suspenso, as métricas da janela de 5 horas e da janela semanal tanto do Claude quanto do ChatGPT.

---

## 2. Arquitetura Zero-Token (Conexão Nativa via Browser)

Como as plataformas web utilizam proteções rigorosas (Cloudflare Turnstile, TLS Fingerprinting e cookies `HttpOnly`), realizar requisições externas por fora do navegador gera bloqueios frequentes. Para contornar isso de forma nativa e segura, o sistema é dividido em dois módulos locais que se comunicam via **WebSocket (`ws://127.0.0.1:8765`)**.

```
[ Aba Claude.ai / ChatGPT.com ]
              │ (Leitura passiva de headers/streams e endpoints GET de sessão)
              ▼
[ Extensão NeuralMeter Bridge (Manifest V3) ]
              │ (WebSocket Local: 127.0.0.1:8765)
              ▼
[ App Desktop NeuralMeter (Windows) ] ──► [ Banco Local SQLite ]
              │
              ▼
[ Popup Flutuante (Always-on-Top) + System Tray ]
```

### 2.1.1. Fonte opcional Claude Code CLI

Como adição opt-in, o app desktop verifica `claude auth status --json` em modo read-only, lê somente credencial OAuth local oficial do Claude Code e consulta `https://api.anthropic.com/api/oauth/usage` por GET HTTPS. Não iniciar inferência, login, refresh, nem acessar `claude.ai`/`chatgpt.com` fora do navegador. Tokens permanecem em memória durante a requisição e nunca são persistidos/logados. Snapshots CLI são somente em memória e ficam separados de Claude Web; ausência de dado válido significa quota desconhecida. Codex CLI está especificado em 2.1.2; Gemini CLI não é tratado como quota Gemini Web.

### 2.1.2. Fonte opcional Codex CLI e seleção de exibição

Codex CLI opcional usa app-server oficial em stdio JSONL (wire sem campo `jsonrpc`): `initialize` e aguarda resposta, notificação `initialized`, `account/read` com `{refreshToken:false}`, depois `account/rateLimits/read`. Métodos allowlist exata; sandbox `read-only`; auth nula/API key não gera falsa quota. Preferir `rateLimitsByLimitId`, fallback `rateLimits`; usar `limitId`/`limitName`, scopes `primary`/`secondary`, duração retornada e `resetsAt` epoch seconds. Não fixar janelas; dados sem reset/duração ficam desconhecidos. Sem geração/login/refresh, sem leitura de auth.json, sem associação a ChatGPT Web. Fonte `Codex / Work`.

Usuário seleciona quotas por fonte/janela/bucket. Preferências de exibição não habilitam coleta; consentimento de cada conector continua separado e opt-in. Gemini Web permanece atividade estimada sem quota oficial.

### 2.1.3. Antigravity IDE (experimental)

Fonte separada de Gemini Web e Gemini CLI. Conector IDE opt-in localiza somente processo/listener descendente de instalação Antigravity validada, examina argumentos apenas desses processos em memória e faz RPC allowlisted `GetUserStatus`/`RetrieveUserQuotaSummary` a listener loopback; nunca varre portas, lê transcripts/prompts, modifica `~/.gemini/antigravity-cli/settings.json`, usa cookies/OAuth externo ou loga CSRF/raw responses. Poller revalida PID/creation-time/porta/CSRF local keyed-HMAC antes/depois das chamadas e watcher local a cada 2,5 s; sem tráfego externo. `remainingFraction` converte para percentual usado; `remainingAmount` sem teto correspondente permanece desconhecido; reset inválido/desatualizado não vira tempo inventado. Buckets/IDs reportados são dinâmicos e individualmente selecionáveis, com limite explícito de 256 e indicador de cobertura parcial.

Documentação oficial CLI descreve campo JSON `quota` para script `statusLine`, mas JSON inclui campos sensíveis (email, transcript path e contexto) e configurar hook exige ação explícita do usuário. `/usage`/`/quota` abre painel TUI, não endpoint JSON standalone. Não configurar automaticamente. Identidade de conta só considerada conhecida se resposta expõe ID estável não-email; ID passa keyed-HMAC efêmero em memória, nunca UI/settings/log/DB. Sem ID estável, UI declara identidade não exposta; troca interna sem sinal observável pode permanecer desconhecida até próximo poll (60 s) e TTL HUD (120 s). Não afirmar detecção instantânea.

Referências históricas: [Codex app-server oficial](https://developers.openai.com/codex/app-server.md); [Antigravity statusLine oficial](https://antigravity.google/docs/cli/statusline/); [Antigravity usage CLI oficial](https://antigravity.google/docs/cli/commands/usage/); protocolo comunitário `n2ns/antigravity-panel` (Apache-2.0), sem uso no leitor CLI. Token Meter fixado em `f8a767a5a187b7c4439111abe4cfb6a3d59019d5`/MIT: adaptado somente parser bounded de seleção de modelo em `antigravity_usage.py`, allowlist canônica impede eco de rótulo privado. Copyright 2026 Galileo Agent Labs e MIT em `src/neuralmeter/LICENSES/TokenMeter-MIT.txt` e `THIRD_PARTY_NOTICES.txt`; nenhum runtime, pricing, tool, DB ou delete API copiado. Sem inferência.

### 2.1. Módulo Collector (Browser Bridge)
* **Extensão Leve (Manifest V3):** Roda silenciosamente no navegador padrão do usuário (Chrome, Edge, Brave, Opera) onde a sessão já está autenticada.
* **Interceptação Passiva:** Escuta os eventos de envio e resposta nas abas `claude.ai` e `chatgpt.com` sem modificar o comportamento da página e sem injetar prompts.
* **Sincronização de Limites Oficiais:** Captura automaticamente cabeçalhos de rate-limit, payloads de erro de limite atingido e timestamps exatos de reset retornados pelas APIs internas das plataformas.

### 2.2. Estratégia de Coleta por Plataforma

| Plataforma | Fonte Primária (Rede) | Dados Extraídos | Janela de 5 Horas | Janela Semanal |
| :--- | :--- | :--- | :--- | :--- |
| **Claude Web** | Rotas de organização, limites e stream de conversa | Headers de rate-limit, timestamp de reset, modelo usado e tamanho do contexto | Calculada via reset oficial do servidor + peso acumulado do contexto | Soma de mensagens e estimativa de tokens por modelo nos últimos 7 dias |
| **ChatGPT Web** | Rotas de conta/limites e stream SSE (`backend-api/conversation`) | Status da conta, modelo utilizado (`gpt-4o`, `o1`, `o3-mini`, etc.) e avisos de limite | Janela deslizante de 3h a 5h por mensagem enviada + sincronização de reset | Agregação de cotas de modelos com trava semanal e volume total de 7 dias |

---

## 3. Requisitos Funcionais (RF)

### RF01 — Monitoramento da Janela de 5 Horas
* **RF01.1 (Cálculo de Janela Deslizante):** O sistema deve registrar o timestamp exato de cada mensagem enviada pelo usuário no navegador.
* **RF01.2 (Ciclo do Claude):** Deve iniciar o cronômetro de 5 horas a partir da primeira mensagem enviada em uma nova janela de uso e sincronizar o horário de reset caso o backend do Claude informe o timestamp oficial.
* **RF01.3 (Ponderação por Contexto no Claude):** Como o Claude consome a cota de 5 horas com base no tamanho total da conversa (histórico reenviado a cada turno), o sistema deve estimar o peso da mensagem somando os caracteres acumulados naquela thread.
* **RF01.4 (Ciclo do ChatGPT):** Deve contabilizar cada mensagem enviada por modelo e expirar individualmente cada interação após a janela correspondente (padrão de 3h ou 5h, configurável por modelo).
* **RF01.5 (Cronômetro de Reset em Tempo Real):** Exibir uma contagem regressiva dinâmica (ex: `Reseta em 01h 42m`) indicando quando a cota será renovada.

### RF02 — Monitoramento de Uso Semanal (7 Dias)
* **RF02.1 (Cotas Semanais de Modelos):** Rastrear limites específicos de modelos que operam com franquia semanal (ex: modelos de raciocínio ou limites semanais da conta).
* **RF02.2 (Histórico Rolante de 7 Dias):** Exibir o total de interações e estimativa de tokens consumidos nos últimos 7 dias para cada provedor.
* **RF02.3 (Reset Semanal):** Permitir a visualização de quando as cotas semanais serão liberadas.

### RF03 — Interface Suspensa no Windows (Floating Popup)
* **RF03.1 (Always-on-Top):** Janela sem bordas (*frameless*) que permanece sobreposta a todas as outras janelas do Windows, podendo ser posicionada em qualquer canto da tela (com *snap* magnético nas bordas do monitor).
* **RF03.2 (Modo Compacto / Pílula):** Visualização mínima exibindo apenas os ícones do Claude e do ChatGPT, suas respectivas barras de progresso da janela de 5 horas e a porcentagem restante.
* **RF03.3 (Modo Expandido):** Ao passar o mouse (*hover*) ou clicar para expandir, o painel exibe:
  * Uso detalhado das 5 horas (porcentagem, mensagens estimadas restantes e relógio de reset).
  * Barra de progresso do uso semanal (7 dias).
  * Último modelo utilizado em cada plataforma.
  * Status de conexão com o navegador (Online / Aguardando aba).
* **RF03.4 (Controle de Opacidade e Click-Through):** Permitir ajustar a transparência da janela (de 20% a 100%) e ativar o modo *Click-Through* (cliques atravessam o popup para não atrapalhar o uso de outros programas abaixo dele).
* **RF03.5 (Bandeja do Sistema / System Tray):** Ícone ao lado do relógio do Windows com menu de contexto para: Mostrar/Ocultar HUD, Alternar Modo Compacto, Configurar Limites Manuais, Iniciar com o Windows e Sair.

### RF04 — Sistema de Alertas e Calibração
* **RF04.1 (Cores Semafóricas):**
  * **Verde:** Uso abaixo de 70% da capacidade estimada.
  * **Amarelo:** Uso entre 70% e 89% (alerta de atenção).
  * **Vermelho:** Uso igual ou superior a 90% ou conta temporariamente bloqueada.
* **RF04.2 (Auto-Calibração):** Caso o usuário atinja o limite real na interface do Claude ou ChatGPT antes de a barra chegar a 100%, a extensão detecta o banner/JSON de bloqueio, crava a barra em 100% imediatamente, captura o horário exato de desbloqueio e ajusta o teto estimado para os próximos ciclos.
* **RF04.3 (Notificação de Cota Renovada):** Emitir uma notificação discreta do Windows (Toast Notification) quando o cronômetro de 5 horas zerar.

### RF05 — Gemini Web experimental
* **RF05.1:** A extensão pode contar envios de texto observados passivamente em `gemini.google.com` e persistir apenas contagens/metadados locais.
* **RF05.2:** Até cotas e resets serem validados por evidência suficiente, HUD deve mostrar quota/reset como **desconhecidos**, sem inventar percentual, limite, janela ou bloqueio. Pode mostrar contagem local de mensagens e tokens aproximados, identificados como estimativa.
* **RF05.3:** Gemini deve ter identidade/provider separados; limites/reset oficiais Claude/ChatGPT nunca podem ser aplicados ao Gemini.
* **RF05.4:** Captura experimental não modifica requests/responses, não faz requisições próprias e não envia texto de prompt ao WS/SQLite/logs.

---

## 4. Requisitos Não-Funcionais (RNF)

* **RNF01 — Desempenho e Consumo de Recursos:** O aplicativo desktop deve consumir menos de 50 MB de memória RAM e menos de 1% de CPU em estado ocioso.
* **RNF02 — Latência de Atualização:** O tempo entre o envio de um prompt no navegador e a atualização visual na barra do popup não deve ultrapassar 500 milissegundos.
* **RNF03 — Privacidade e Segurança:** 100% dos dados devem permanecer na máquina local (`localhost`). O programa não deve salvar o conteúdo confidencial dos prompts caso o usuário opte por registrar apenas a contagem de caracteres/tokens e metadados.
* **RNF04 — Persistência:** Todos os dados das janelas de 5 horas e 7 dias devem ser persistidos em disco (`SQLite`) para que o fechamento do app ou reinicialização do Windows não zere os contadores.

---

## 5. Stack Tecnológica Recomendada

### Opção 1: Python Nativo (Desenvolvimento Rápido e Leve)
* **Linguagem:** Python 3.12+
* **Interface Gráfica (HUD & Tray):** `PySide6` (Qt for Python) utilizando flags `Qt.WindowStaysOnTopHint`, `Qt.FramelessWindowHint` e `Qt.Tool`.
* **Comunicação Local:** Biblioteca `websockets` ou `FastAPI` rodando em background thread.
* **Banco de Dados:** `sqlite3` nativo.
* **Build/Executável:** `PyInstaller` ou `Nuitka` (gera `.exe` único para Windows).

### Opção 2: Tauri v2 + React (Visual Web Moderno e Baixo Consumo)
* **Backend Desktop:** `Rust` (via Tauri v2) gerenciando janela transparente sobreposta, System Tray e SQLite.
* **Frontend (HUD):** `React` + `TypeScript` + `TailwindCSS`.
* **Extensão do Navegador:** TypeScript (Manifest V3) com `content_script` e `background service worker`.

---

## 6. Modelo de Dados Local (SQLite)

```sql
-- Tabela de eventos de uso capturados em tempo real
CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,              -- 'claude' | 'chatgpt' | 'gemini' (experimental counts)
    model_name TEXT NOT NULL,            -- ex: 'claude-3-7-sonnet', 'gpt-4o', 'o3-mini'
    conversation_id TEXT,                -- ID da conversa para calcular acúmulo de contexto
    prompt_chars INTEGER DEFAULT 0,      -- Tamanho da mensagem enviada
    context_chars INTEGER DEFAULT 0,     -- Tamanho acumulado estimado da thread
    weight_units REAL DEFAULT 1.0,       -- Peso calculado da interação na cota
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- Tabela de estado atual e limites sincronizados por provedor
CREATE TABLE IF NOT EXISTS provider_state (
    provider TEXT PRIMARY KEY,           -- 'claude' | 'chatgpt'
    plan_tier TEXT DEFAULT 'pro',        -- 'free' | 'pro' | 'plus' | 'max'
    window_5h_max_units REAL DEFAULT 45.0,
    window_5h_reset_at DATETIME,         -- Timestamp oficial caso reportado pela API
    weekly_max_units REAL DEFAULT 500.0,
    weekly_reset_at DATETIME,
    is_rate_limited INTEGER DEFAULT 0,   -- 0 = Liberado, 1 = Bloqueado no momento
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- Índices para consultas rápidas de janelas de tempo
CREATE INDEX IF NOT EXISTS idx_usage_provider_time 
ON usage_events (provider, created_at);
```

---

## 7. Fluxo de Funcionamento (Passo a Passo)

1. **Inicialização:** O usuário inicia o `NeuralMeter.exe` no Windows. O popup flutuante aparece no canto da tela e abre o servidor WebSocket local na porta `8765`.
2. **Conexão do Browser:** Ao abrir o navegador no `claude.ai` ou `chatgpt.com`, a extensão **NeuralMeter Bridge** conecta-se automaticamente ao WebSocket local e muda o indicador do popup para "Conectado".
3. **Captura Passiva:** O usuário envia uma mensagem no Claude ou ChatGPT. A extensão intercepta o evento de envio e os cabeçalhos da resposta, calculando o tamanho do texto sem fazer nenhuma nova requisição aos servidores da IA.
4. **Processamento Local:** O app recebe o evento, grava no SQLite e recalcula instantaneamente:
   * O percentual consumido na janela de **5 horas**.
   * O percentual consumido na janela **semanal (7 dias)**.
   * O tempo restante para o próximo reset.
5. **Atualização Visual:** O popup no Windows atualiza as barras de progresso em tempo real com animação suave.

---

## 8. Roadmap de Desenvolvimento

### Fase 1 — Core e Extensão (MVP Funcional)
* [ ] Criar banco de dados SQLite e motor de cálculo das janelas de 5h e 7 dias.
* [ ] Desenvolver servidor WebSocket local no app desktop.
* [ ] Criar a extensão Manifest V3 para capturar envios de mensagens e modelos usados no `claude.ai` e `chatgpt.com`.

### Fase 2 — Interface Suspensa (Windows HUD)
* [ ] Construir a janela *Frameless* e *Always-on-Top* com modo Compacto e Expandido.
* [ ] Adicionar ícone na bandeja do sistema (*System Tray*) e salvamento da posição da janela na tela.
* [ ] Implementar modo *Click-Through* e controle de opacidade.

### Fase 3 — Calibração Inteligente e Polimento
* [ ] Implementar detecção automática de bloqueio (Rate Limit) e captura do horário exato de reset oficial.
* [ ] Adicionar cálculo de peso progressivo por tamanho de contexto para conversas longas no Claude.
* [ ] Gerar instalador executável para Windows (`.exe` / `.msi`).
