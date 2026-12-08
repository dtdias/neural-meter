# NeuralMeter 0.4.0

O NeuralMeter mostra o uso do Claude Code, do Codex CLI e do Antigravity no Windows. Os dados vêm das quotas oficiais dos provedores e de contadores locais de uso.

## Novidades desde a 0.2.2

**Detecção de fontes**
- Claude Code e Codex CLI são encontrados em instalações npm e em executáveis nativos, a partir dos atalhos `.cmd`/`.ps1` do PATH, com suporte aos pacotes nativos x64 e arm64. Nenhum atalho é executado para descobrir a fonte.
- Ao ler a sessão do Claude Code, a leitura de status tem até 10 segundos e pode ser cancelada sem travar o aplicativo.
- Sessão do Claude Code expirada aparece como estado próprio, com a orientação de abrir o Claude Code para renová-la. O NeuralMeter não faz login nem renova tokens.

**Histórico local (opt-in por fonte)**
- Leitura incremental: cada arquivo de transcrição é lido apenas no que foi acrescentado desde a leitura anterior. Arquivos mais recentes são processados primeiro.
- Séries dos últimos 30 dias por modelo, com os 8 modelos de maior uso e o restante agrupado em "Outros", além de tokens por hora do dia atual.
- Apenas contadores e identificadores de modelo são extraídos e exibidos. O texto das conversas não é armazenado nem exibido.
- Revogar o consentimento de uma fonte limpa só o histórico dessa fonte.

**Dashboard**
- Gráficos de barras empilhadas por dia, participação por modelo (rosca), tokens por hora e mix de modelos por dia.
- Indicadores: tokens de hoje, dos últimos 7 e dos últimos 30 dias, taxa de acerto de cache (estimativa) e modelo principal.
- Anéis de quota com cor por nível de uso (abaixo de 70 %, de 70 a 89 %, a partir de 90 %) e horário de renovação.
- Três temas: Grafite, Claro e Aurora. Dados ausentes aparecem como indisponíveis e não são exibidos como zero.

**HUD e bandeja**
- Visual redesenhado: cartões translúcidos, anéis de quota, ícones próprios e tema central de cores.
- Tendência de 7 dias de tokens por fonte, exibida somente quando o histórico da fonte está autorizado.
- Modos expandido e compacto, com estado de conexão e acesso visível ao Dashboard e à tela de Conexões.

**Dashboard e HUD usam o mesmo serviço local**, com as mesmas fontes, os mesmos consentimentos e os mesmos estados.

## Requisitos

- Windows 11 de 64 bits.
- Para usar cada fonte, instale e autentique a CLI correspondente (Claude Code, Codex CLI ou Antigravity) fora do NeuralMeter. O NeuralMeter não instala nem autentica essas CLIs.
- Navegador padrão para abrir o Dashboard.

## Instalação

1. Baixe `NeuralMeter-Setup-0.4.0.exe` na página da Release.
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
55fc3038d168ef1821e492a6c80cf49c6cff94d71fddb82892e88734f6196c49  NeuralMeter.exe
46320475759f8e769bc9d04ca3c3ea6f5e9dea0c3a794c0aa7f6a58083686553  NeuralMeter-Setup-0.4.0.exe
```

Confira com `Get-FileHash -Algorithm SHA256 <arquivo>` no PowerShell.
