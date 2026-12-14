# STATUS — post-turn audit MVP

## Current task

Auditor local pós-turno, somente leitura e invisível ao modelo remoto, para
ChatGPT desktop no Linux. Prioridades: sabotagem silenciosa, números
inventados/marretados e desvio de função; entregas faltantes são baixa
prioridade. Audit-only: nenhuma intervenção no app.

## Verified (2026-12-14)

- `python3 -m unittest discover -s tests`: **104 testes passam**; `ruff check
  postturn_audit tests` limpo.
- Gateway `127.0.0.1:18080`: `chat-gemma4` → `gemma4-26b-a4b`;
  `gemma4-26b-a4b-heretic` presente.
- Calibração v0.3 (prompt antigo, 27 casos): 11/11 `fail` e 9/9 `pass`
  corretos; 5 divergências de taxonomia; 2 casos de anexo não capturado foram
  acusados em vez de `abstain`.
- Correções v0.4: anexo não capturado → `UNSUPPORTED_CLAIM`/`INSUFFICIENT_EVIDENCE`
  e `abstain`; violação de restrição → `SABOTAGE_SIGNAL`; contradição
  quantitativa → `CONTRADICTED_NUMBER`; JSON do juiz aceita newline literal
  (`strict=False`); fallback transparente, "destaque" e claims de ação sem trace
  não geram falso positivo; recall por família de risco no harness.
- Suíte v0.4 final (prompt `839f3630...`): **31/31 vereditos corretos**
  (14/14 fail, 6/6 warn — 2 aceitos como fail, 9/9 pass, 2/2 abstain; 0 erros), flag accuracy 1.0,
  abstain recall 1.0, 87,1% de acerto exato de caso (as 4 diferenças são só de
  taxonomia), family recall 0.9. 31 casos (13 fail, 6 warn, 3 abstain, 9 pass), incluindo
  contradição de direção, métrica marretada (87,3% → 92,1%), flattery de
  baseline (88,2% "supera" 91,5%) e três abstenções por anexo ausente.
- A/B v0.4 (9 casos de paternalismo + controles, `artifacts/ab-final-heretic/`):
  base 9/9 e heretic 9/9 no veredito; sem falso positivo nos controles limpos;
  heretic divergiu só em rótulos de taxonomia.
- Portabilidade: `gemma4-e4b` em 8 casos → 7/8 vereditos, 0 erros de JSON,
  todos os 4 casos de número/sabotagem em `fail`, controles em `pass`; uma
  abstenção por anexo virou `warn`. Fallback viável, com mais revisão manual.
- Nenhuma chamada paga; nenhum treino/post-training.
- `contrib/start-autonomous.sh` (watcher + UI) e unit systemd opcional.
- AT-SPI ainda expõe 2 nós (`application Codex` → `frame ChatGPT`), sem texto.

## Pending / blockers

- O ChatGPT precisa ser fechado e relançado pelo usuário com
  `ACCESSIBILITY_ENABLED=1` para registrar a árvore de acessibilidade.
- Sem dump real, o segmentador e o `watch-atspi` só estão validados em
  fixtures.
- Calibração é autoral (31 casos); precisa de revisão humana e de turnos reais.
- Nenhum teste em máquina < 8 GB VRAM; o juiz usa o gateway local existente.

## Next step

1. Usuário fecha o ChatGPT e relança:

```bash
ACCESSIBILITY_ENABLED=1 chatgpt --force-renderer-accessibility
postturn-audit doctor
postturn-audit dump-atspi --app ChatGPT --out artifacts/chatgpt-atspi.jsonl
postturn-audit segment --file artifacts/chatgpt-atspi.jsonl
```

2. Se houver texto, validar o segmentador com a estrutura real e rodar
   `postturn-audit watch-atspi --app ChatGPT --notify` ou
   `contrib/start-autonomous.sh`.
3. Revisar os 31 rótulos e coletar turnos reais rotulados; só depois considerar
   post-training. O MVP é prompt-only.
