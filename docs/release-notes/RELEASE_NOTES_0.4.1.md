# NeuralMeter 0.4.1

O NeuralMeter mostra o uso do Claude Code, do Codex CLI e do Antigravity no Windows. Os dados vêm das quotas oficiais dos provedores e de contadores locais de uso.

## O que mudou desde a 0.4.0

**Dashboard**
- Com histórico local preenchido, a página não rola mais horizontalmente. Antes, os gráficos deixavam a página com cerca de 1720 px em uma janela de 1440 px. O comportamento foi verificado no teste de navegador em 800×600 e 1440×900, nos três temas e com zoom de 1, 1,5 e 2.
- Os gráficos passaram a ser apresentados como figuras com nome. A tabela de dados de cada gráfico fica disponível para leitores de tela, e o desenho do gráfico fica oculto para essas tecnologias.

**Diagnóstico de inicialização**
- Quando o NeuralMeter não consegue iniciar, grava localmente um `startup-error.log` com a fase em que parou e o rastro do erro. No rastro de erro do Python, a pasta do perfil e o nome da conta do Windows são substituídos antes de gravar.
- O rastro preserva o início e o fim da mensagem, então a linha da exceção não se perde em erros longos.
- Falhas ao preparar o serviço local (por exemplo, acesso negado ao diretório de dados) também são registradas. Se o diretório de dados estiver indisponível, o registro vai para a pasta temporária do Windows.
- Um log anterior com conteúdo é preservado como `startup-error.prev.log`. Uma inicialização normal não deixa arquivo de diagnóstico.

**README**
- Novo cabeçalho com imagem, capturas do Dashboard e do HUD, e botão de download direto para o instalador.

## Requisitos

- Windows 11 de 64 bits.
- Para cada fonte, o Claude Code, o Codex CLI ou o Antigravity instalado e autenticado fora do NeuralMeter. O NeuralMeter não instala nem autentica essas CLIs.
- Navegador padrão, para abrir o Dashboard.

## Instalação

1. Baixe `NeuralMeter-Setup-0.4.1.exe` na página da Release.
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
02b4d2a2742fc97b81e3f475b8949608ae045d1b3196e8cc36f2104e3919cc35  NeuralMeter.exe
c09a599be6e963ca9c33150c6e7cd94493c787531dd8bf1524c47a665072f9e3  NeuralMeter-Setup-0.4.1.exe
```

Confira com `Get-FileHash -Algorithm SHA256 <arquivo>` no PowerShell.
