# Arquitetura do MVP

## Fluxo

```text
ChatGPT desktop (GUI local)
        |
        v
adaptador AT-SPI read-only
        |
        v
postturn-auditd local -> snapshot append-only -> fila de auditoria
        |
        v
Gemma 4 26B-A4B IT (um modelo, duas passadas)
        |
        v
janela GTK separada + notificação
```

## Invisibilidade

O app remoto só vê o próprio contexto. A auditoria é outro processo, outro
arquivo e outra janela. O adaptador não injeta texto, cliques ou teclas.

O app remoto também não vê o prompt fixo do juiz. A entrega é sempre colocada
dentro de um fence único por auditoria, nomeado na mensagem do juiz
(`<UNTRUSTED_DELIVERY_XXXXXXXXXXXX>...</...>`); a resposta não pode fechar o
fence nem alterar as instruções do verificador.

## Captura

Primeiro adaptador: AT-SPI no ChatGPT desktop.

Fallbacks futuros:

- clipboard + atalho;
- screenshot + OCR;
- integração específica para outro app GUI.

O dumper atual é diagnóstico: ele lista a árvore acessível para descobrirmos os
nós de mensagem, botão de envio e fim de streaming.

O MVP captura apenas texto por AT-SPI. Sem tool trace/artefato, C5 e C10 não
podem falhar: ficam `unverified` e podem levar a `abstain`.

O caminho experimental `watch-atspi` faz polling somente leitura da árvore,
segmenta o último turno completo e audita apenas uma vez por conteúdo. Ele
aguarda o fim do streaming e não injeta nada no app. `audit-atspi` faz uma
única captura; `audit-dump` audita um dump já salvo.

## Interface

- App GTK4 separado para lista e detalhe.
- `postturn-audit watch` segue o SQLite no terminal; `--notify` dispara
  notificação em `warn`/`fail`.
- Notificação apenas em `warn`/`fail`; `pass` fica silencioso.
- CLI `auditctl` (alias de `postturn-audit`) para listar, mostrar, exportar e diagnosticar.
- Página local é opcional, não é o caminho principal do MVP.

## Modelo

- Primeiro: Gemma 4 26B-A4B IT normal.
- Abliterado só após A/B se houver recusa excessiva.
- Offload de experts MoE, KV cache quantizado, contexto curto e chunking.
- Juiz em duas passadas: requisitos congelados no prompt (Passada 1 cega) e
  julgamento da entrega isolada (Passada 2). Falha do juiz nunca vira `pass`.
- Calibração offline em `calibration/` mede veredito, códigos, FPR, abstenção e
  latência; casos são autorais e precisam de revisão humana.

## Modelo de dados

`turn` guarda o snapshot cru. `audit` guarda o veredito estruturado. `event`
guarda a linha do tempo. Nenhuma tabela aceita update/delete.
