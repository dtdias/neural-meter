# NeuralMeter 0.4.4

O NeuralMeter mostra o uso do Claude Code, do Codex CLI e do Antigravity no Windows. Os dados vêm das quotas oficiais dos provedores e de contadores locais de uso.

## O que mudou desde a 0.4.3

**Antigravity**
- Ao reabrir o NeuralMeter, o rodapé do card do Antigravity mostra "Fonte local detectada" quando o executável `agy.exe` é encontrado no caminho oficial ou no PATH. A verificação é só de arquivo: o agy não é executado ao abrir.
- Nenhuma quota ou identidade do Antigravity é guardada entre execuções. A quota do Antigravity continua sendo consultada somente quando você pede, pelo botão de atualizar.

**Dashboard e gráficos**
- Barras e fatias dos gráficos não recebem mais foco pelo teclado. Os valores de cada barra e fatia estão na tabela acessível de cada gráfico, e aparecem ao passar o ponteiro sobre o gráfico.
- Gráficos sem dados não se anunciam mais como figura vazia para leitores de tela.

**Inicialização**
- Se a porta do Dashboard já estiver em uso, o NeuralMeter registra no `startup-error.log` a mensagem "Porta local X indisponível para o Dashboard", na fase `dashboard_bind`, e encerra com o mesmo código de saída de antes. A mensagem no console não muda.

## Requisitos

- Windows 11 de 64 bits.
- Para cada fonte, o Claude Code, o Codex CLI ou o Antigravity instalado e autenticado fora do NeuralMeter. O NeuralMeter não instala nem autentica essas CLIs.
- Navegador padrão, para abrir o Dashboard.

## Instalação

1. Baixe `NeuralMeter-Setup-0.4.4.exe` na página da Release.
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
72b704063eea6bf306577f874ef1285ada25b040ce558c863db3cb7e4cccc096  NeuralMeter.exe
2192cc8db219883107d43ce9b8638d9e81abdd2edf414a044aeca95b50911e94  NeuralMeter-Setup-0.4.4.exe
```

Confira com `Get-FileHash -Algorithm SHA256 <arquivo>` no PowerShell.
