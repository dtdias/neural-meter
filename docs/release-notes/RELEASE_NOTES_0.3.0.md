# NeuralMeter 0.3.0 — candidata em `dev`

Esta versão candidata reúne novas conexões locais, Dashboard e HUD. Ainda não foi publicada. O workflow de `dev` gera artefatos de validação do GitHub Actions, não assets de Release. Publicação externa continua pendente.

## Novidades

- Dashboard HTTP local e HUD/tray abrem juntos, compartilham um único serviço de fontes e mostram o mesmo estado de conexão, consentimento e disponibilidade.
- Fontes locais Claude Code, Codex CLI e uma conexão Antigravity. Adapters Antigravity mantêm capacidades distintas; histórico local opcional continua opt-in separado.
- Extensão de navegador e coleta de conversas/browser não fazem parte desta versão.
- Guias manuais ajudam a conectar cada fonte; abrir guia não concede consentimento nem autentica.
- Quotas desconhecidas permanecem desconhecidas. `0%` só aparece com zero explícito e observação fresca; falha, expiração, troca de identidade e desconexão limpam dados públicos antigos.
- Teclado e navegação por abas, links entre Dashboard e HUD, layout responsivo e pedidos de atualização com escopo/cooldown visíveis.
- Workers e callbacks têm cancelamento, prazo, proteção contra resultado obsoleto e encerramento coordenado.

## Usar

- Execute `NeuralMeter-Setup-0.3.0.exe` para instalar para o usuário atual. Desinstalação preserva dados locais do NeuralMeter.
- `NeuralMeter.exe` inicia HUD e Dashboard local. Por padrão, abre Dashboard no navegador. `--no-browser` suprime só navegador; `--port 0` seleciona porta efêmera.
- Em desenvolvimento, rode `uv run neuralmeter --port 0 --no-browser` na raiz do repositório.
- Conecte fontes explicitamente pela interface. O app não solicita login nem inicia refresh OAuth. Porém, `agy usage`, após ação explícita, pode renovar OAuth ou escrever configuração internamente; ausência desses efeitos não foi comprovada. Nenhum autorun novo do Windows é habilitado.

## Validação e limites

- Artefatos de CI disponíveis apenas em runs de PR para `dev` e push em `dev`; arquivos são EXE, Setup e SHA-256. Não são Release assets nem builds assinados.
- Testes usam fixtures sintéticas. Não provam quota real, comportamento de conta real, DPI físico ou latência do provider.
- Dois crashes Qt `0xC0000374` foram observados sem causa isolada. Trinta ciclos no mesmo processo e trinta isolados são amostra limitada, sem garantia universal de estabilidade.
- Inicialização com settings reais não foi validada nesta etapa; alegação original de teste com configuração real não foi reproduzida.
- Setup foi compilado, mas não instalado, e não possui assinatura digital.
- Antigravity CLI usage só roda após ação explícita de conectar/atualizar. Histórico Antigravity exige opt-in separado.
- Nenhuma tag ou publicação automática é criada por este workflow. Publicação externa permanece pendente.
