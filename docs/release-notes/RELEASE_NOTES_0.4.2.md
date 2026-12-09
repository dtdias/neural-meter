# NeuralMeter 0.4.2

O NeuralMeter mostra o uso do Claude Code, do Codex CLI e do Antigravity no Windows. Os dados vêm das quotas oficiais dos provedores e de contadores locais de uso.

## O que mudou desde a 0.4.1

**Antigravity**
- A quota obtida pelo Antigravity CLI fica visível por até 30 minutos depois da última atualização, ou até a janela de reset terminar. O card mostra a idade do dado ("Atualizado há X min") e a ação de renovação.
- Quando uma quota obtida nesta execução expira, por tempo ou porque a janela de reset já passou, a quota sai do painel, o card mostra "Quota expirada" e aparece o botão "Atualizar quota do agy".
- A ação de atualizar é explícita: nada é consultado em segundo plano nem ao abrir o aplicativo.
- O Dashboard e o HUD mostram a idade do dado e o botão de atualizar quando a fonte está autorizada.
- Depois de expirar, o card continua indicando que a fonte local foi detectada, enquanto o NeuralMeter estiver aberto.

**Rótulos de estado**
- Só dados disponíveis aparecem em verde. Estados expirados, desconhecidos ou indisponíveis aparecem em cinza.
- Os rótulos longos quebram em linhas em vez de serem cortados.

**Servidor local**
- Quando o navegador fecha a conexão antes de receber a resposta, o servidor local encerra a resposta em silêncio, sem registrar erro no log.

## Requisitos

- Windows 11 de 64 bits.
- Para cada fonte, o Claude Code, o Codex CLI ou o Antigravity instalado e autenticado fora do NeuralMeter. O NeuralMeter não instala nem autentica essas CLIs.
- Navegador padrão, para abrir o Dashboard.

## Instalação

1. Baixe `NeuralMeter-Setup-0.4.2.exe` na página da Release.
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
5420c39d491e3e5f8693becddd4054ed35bca3e436ff30994d5a0e42d1027d6f  NeuralMeter.exe
429c896779d13de8c56ab813e4547ca816c6afc7485e5ef14663cac67b0deac0  NeuralMeter-Setup-0.4.2.exe
```

Confira com `Get-FileHash -Algorithm SHA256 <arquivo>` no PowerShell.
