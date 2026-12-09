# NeuralMeter 0.4.3

O NeuralMeter mostra o uso do Claude Code, do Codex CLI e do Antigravity no Windows. Os dados vêm das quotas oficiais dos provedores e de contadores locais de uso.

## O que mudou desde a 0.4.2

**Escolha de fontes exibidas**
- Você escolhe quais fontes aparecem no HUD e no Dashboard: Claude Code, Codex CLI e Antigravity. Todas aparecem por padrão.
- No HUD, a escolha fica no menu da bandeja, em "Quotas exibidas…", no diálogo "Fontes e quotas exibidas". Em Conexões, cada fonte tem o controle "Exibir no painel". No Dashboard, há o grupo "Fontes exibidas" ao lado do seletor de tema e um controle em cada fonte da seção de consentimento. A escolha é a mesma no HUD, em Conexões e no Dashboard e é guardada nas suas preferências.
- Ocultar uma fonte não a desconecta, não interrompe a leitura dos dados e não apaga o que já foi lido. Mostrar uma fonte não autoriza a leitura: a autorização continua separada e vale para cada fonte.
- Com todas as fontes ocultas, o HUD e o Dashboard mostram o aviso "Nenhuma fonte exibida" com a ação "Escolher fontes exibidas".
- No cabeçalho do HUD, a contagem de IAs conectadas considera somente as fontes exibidas, por exemplo "1 de 2 IAs exibidas conectadas" (em janelas estreitas aparece "1/2", com a frase completa na dica).

**Conexões**
- O controle "Exibir no painel" tem texto e indicador legíveis nos estados marcado e desmarcado. O texto tem contraste de pelo menos 4,5:1 sobre o fundo do cartão.
- O foco do teclado aparece como borda branca no indicador.

**HUD**
- Em janelas estreitas, os botões "Dashboard" e "Conexões" ficam em uma segunda linha e não são cortados, mesmo com fonte ampliada.

**Dashboard**
- Nos tamanhos e zooms CSS testados (1440×900 e 800×600, zoom CSS 1, 1,5 e 2), a página não tem rolagem horizontal. Os rótulos da seção de consentimento quebram em linhas em vez de estourar a largura.

## Requisitos

- Windows 11 de 64 bits.
- Para cada fonte, o Claude Code, o Codex CLI ou o Antigravity instalado e autenticado fora do NeuralMeter. O NeuralMeter não instala nem autentica essas CLIs.
- Navegador padrão, para abrir o Dashboard.

## Instalação

1. Baixe `NeuralMeter-Setup-0.4.3.exe` na página da Release.
2. Execute o instalador. Ele instala para o usuário atual, sem exigir privilégios de administrador, em `%LOCALAPPDATA%\Programs\NeuralMeter`.
3. Abra o NeuralMeter pelo atalho do menu Iniciar. O HUD e o Dashboard iniciam juntos.

O instalador oferece, desmarcados por padrão, o atalho na área de trabalho e a inicialização com o Windows.

Para usar sem instalar, baixe `NeuralMeter.exe` e execute-o diretamente.

## Uso

- `NeuralMeter.exe` abre o HUD e o Dashboard local em `127.0.0.1`. Por padrão, o Dashboard abre no navegador.
- `--no-browser` não abre o navegador; HUD e Dashboard continuam ativos.
- `--port 0` escolhe uma porta livre automaticamente.
- Conecte cada fonte pela tela de Conexões. Nenhum dado de uso é consultado ou lido até você autorizar a fonte.

## Verificação de integridade

SHA-256 dos artefatos desta Release:

```
c8555c515cbd81e745b25d92ebe7070c26028ecf8474c901b304bab04aacc704  NeuralMeter.exe
8cb93acd4ceefa9eb364dba8171ca9c887c8c8194290d99bd1fc8c9cd3af244f  NeuralMeter-Setup-0.4.3.exe
```

Confira com `Get-FileHash -Algorithm SHA256 <arquivo>` no PowerShell.
