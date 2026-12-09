# NeuralMeter 0.4.5

O NeuralMeter mostra o uso do Claude Code, do Codex CLI e do Antigravity no Windows. Os dados vêm das quotas oficiais dos provedores e de contadores locais de uso.

## O que mudou desde a 0.4.4

**HUD expandido**
- Ao ocultar uma fonte, a janela deixa de reservar espaço vazio. Com duas fontes exibidas, o HUD fica só com as colunas dessas duas fontes.
- Os cartões aparecem inteiros, sem barra de rolagem, quando cabem na área de trabalho.
- Quando a área de trabalho é menor que os cartões, a rolagem começa do topo a cada mudança de fontes exibidas, e o título de cada cartão fica visível.
- Quando a janela fica na metade direita da tela, a borda direita permanece no mesmo lugar ao mostrar ou ocultar fontes.

## Requisitos

- Windows 11 de 64 bits.
- Para cada fonte, o Claude Code, o Codex CLI ou o Antigravity instalado e autenticado fora do NeuralMeter. O NeuralMeter não instala nem autentica essas CLIs.
- Navegador padrão, para abrir o Dashboard.

## Instalação

1. Baixe `NeuralMeter-Setup-0.4.5.exe` na página da Release.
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
2c79541002fd67b3ecd42e0a00d604a12552d63d9a054119a99f506fdd365569  NeuralMeter.exe
ca7b0b3cdb85600c9850f0968b967d06d601291b81d9d4097d53c5269bb5baa8  NeuralMeter-Setup-0.4.5.exe
```

Confira com `Get-FileHash -Algorithm SHA256 <arquivo>` no PowerShell.
