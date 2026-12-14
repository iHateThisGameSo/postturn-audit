# Segmentador AT-SPI (experimental)

`postturn_audit/segment.py` reconstrói a árvore de acessibilidade de um dump
JSONL e tenta separar mensagens de usuário e de assistente. Ele é **somente
leitura e offline**: não acessa o app, a GPU, a área de transferência ou
qualquer provedor. Nenhum dump real com texto foi validado ainda; as fixtures
deste repositório são **sintéticas** e servem para testar o contrato, não para
afirmar como o ChatGPT desktop expõe sua árvore.

O segmentador vê apenas o rastro visível. Isso não prova intenção nem
completude: a validade do monitor depende de testar rastros honestos,
ambíguos e adversariais (KB `RT-FRT-011`, `RT-EVL-005`). Por isso a saída
marca confiança e nunca inventa papéis quando não há label ou dica de papel.

## Contrato de entrada

Uma linha JSON por nó, no formato gravado por
`postturn_audit/atspi_capture.py`:

```json
{"app":"Codex","pid":8909,"depth":1,"path":"/app[14]/0","role":"frame","name":"ChatGPT","description":"","text":null,"interfaces":["Accessible"],"child_count":1}
```

Campos usados:

- `path`: identidade do nó, como `/app[14]/0/3`.
- `depth`: profundidade declarada; divergências geram aviso, mas o `path` manda.
- `role`, `name`, `description`, `text`: conteúdo e pistas de acessibilidade.
- `child_count`: usado para detectar dump truncado ou cortado por `--max-nodes`.
- `app`, `pid`, `interfaces`: preservados na árvore; não entram no texto.

Tolerâncias:

- linhas fora de ordem são aceitas; a árvore é montada depois da leitura;
- linha JSON inválida (por exemplo, última linha truncada) é pulada com aviso e
  `stats.truncated=true`;
- `path` ausente com `depth` é sintetizado como `/anon[linha]` e marcado com aviso;
- pai ausente vira raiz órfã com aviso, em vez de perder a subárvore;
- `child_count` diferente do número de filhos gera aviso de possível truncamento;
- caminhos duplicados mantêm o primeiro nó e avisam.

## Contrato de saída

`segment_dump(path)` retorna:

```json
{
  "messages": [
    {"role": "user|assistant|unknown", "text": "...", "paths": ["..."],
     "confidence": "high|medium|low", "reason": "label:..."}
  ],
  "latest_turn": {"prompt": "...", "response": "...", "turn_index": 2},
  "streaming": false,
  "stats": {"nodes": 37, "roots": 1, "messages": 4, "roles": {}, "warnings": 0},
  "warnings": []
}
```

- `latest_turn` é o último par completo usuário → assistente. `turn_index` é o
  índice **zero-based** da mensagem do usuário dentro de `messages`.
- Blocos consecutivos de assistente depois de um prompt são unidos.
- Um bloco `unknown` entre prompt e resposta quebra o par; não é atribuído a
  nenhum dos dois.
- Se `streaming=true`, `latest_turn` é `null` porque a última resposta pode
  estar incompleta. A resposta parcial continua em `messages`.
- `confidence=high` indica label explícito; `medium` indica label com extração
  por fronteira ou bloco `article` com dica de papel; `low` indica fallback sem
  dica de papel.
- `paths` contém somente os nós que contribuíram com texto (mais o nó do label,
  quando ele carrega corpo inline).

CLI:

```bash
python3 -m postturn_audit.segment --file DUMP.jsonl
python3 -m postturn_audit.segment --file DUMP.jsonl --json
```

Códigos de saída: `0` se há `latest_turn` completo; `2` se a árvore foi lida mas
não há turno completo (inclui streaming e papéis desconhecidos); `1` em erro de
leitura/parse fatal. O resumo padrão é legível; `--json` imprime tudo.

## Heurísticas

### Estratégia principal: labels

Um nó é label quando seu texto, nome ou descrição casa com:

- `You said:` / `Você disse:` / `Voce disse:` → usuário;
- `ChatGPT said:` / `O ChatGPT disse:` / `ChatGPT:` / `Assistant:` /
  `Assistente:` → assistente.

O corpo é extraído do menor escopo que contém o label e nenhum outro label.
Isso normalmente corresponde ao container da mensagem. Se o label é irmão de
outros labels no mesmo container, o extrator coleta os irmãos seguintes até o
próximo label e para em containers que já contêm o próximo label, para não
vazar texto da mensagem seguinte. Labels com corpo inline
(`You said: pergunta`) são aceitos.

Preferência por folhas: quando um `paragraph` agrega o mesmo texto de seus
`static text` filhos, só as folhas entram. Texto idêntico é deduplicado.
Botões, menus, toolbar, status bar e outros nós de UI nunca são concatenados ao
texto da mensagem, mesmo que estejam dentro do container.

### Estratégia secundária: `article` / `paragraph`

Sem labels, o segmentador usa:

1. dois ou mais `article` irmãos/topo-de-árvore, cada um como bloco;
2. um `article` com múltiplos grupos de `paragraph` irmãos, cada grupo como bloco;
3. grupos de `paragraph` irmãos, ou, na ausência destes, grupos de
   `static text` irmãos.

O papel vem apenas de `name`/`description` do bloco ou de até três ancestrais
(nunca do nome genérico do frame). Exemplos: `Message from user` → `user`;
`ChatGPT response` → `assistant`. Sem dica, o papel fica `unknown`; **não há
alternância posicional inventada**. Assim, um fallback sem labels pode listar
blocos corretamente e ainda não produzir `latest_turn`.

Essa estratégia pode juntar vários parágrafos da mesma mensagem ou, se a
conversa inteira estiver num único `article`/container, produzir um bloco único.
Ela é conservadora, não onisciente.

### Streaming

`detect_streaming` retorna verdadeiro quando existe:

- botão (`push button`, `button`, `toggle button`) com nome `Stop generating`,
  `Parar de gerar`, `Stop`, `Parar` ou variantes próximas; ou
- `status bar`, `label`, `static text` ou `text` com exatamente `Stop`,
  `Stop generating`, `Parar` ou `Parar de gerar`.

O dump não expõe estado habilitado/visível. Um botão pode continuar na árvore
desabilitado, e um botão que só aparece no hover pode não estar no dump. Um
texto de mensagem que seja exatamente `Stop`/`Parar` também pode ser confundido
com indicador. O resultado é uma dica, não prova de stream ativo.

## Limitações conhecidas

- Nenhuma árvore real do ChatGPT desktop com texto foi medida; os resultados
  acima descrevem o parser, não o app.
- Chromium/Electron pode virtualizar conversas longas, colapsar nós ou expor
  código/tabelas de forma parcial. O que não estiver no dump não pode ser
  segmentado.
- Nomes de role e labels variam por versão, locale e configuração de
  acessibilidade. Novos labels precisam de fixture e teste.
- Um label dentro do texto de uma mensagem (`You said: ...` como citação) pode
  ser confundido com fronteira; a saída conservadora evita atribuir texto de UI,
  mas não elimina esse risco.
- A extração por label assume que o corpo vem depois do label. Layouts que
  coloquem o corpo antes do label podem perder texto; o aviso/`confidence`
  sinaliza o caminho usado, mas não corrige a estrutura.
- O fallback sem labels não sabe quem falou; `unknown` é intencional.
- O segmentador não avalia verdade, intenção ou sabotagem. Ele apenas fornece
  prompt/resposta observáveis para o auditor pós-turno.

## Como validar com um dump real

O dump precisa ser gerado pelo usuário na sessão gráfica, com o app aberto. Use
o alias `atspi-apps` (ou `postturn-audit atspi-apps`) para listar os apps:

```bash
cd /home/ppucci/.local/share/codex-lyber/workspace/postturn-audit
postturn-audit atspi-apps
postturn-audit atspi-check --app Codex
postturn-audit dump-atspi --app Codex --out artifacts/chatgpt-atspi.jsonl
python3 -m postturn_audit.segment --file artifacts/chatgpt-atspi.jsonl
python3 -m postturn_audit.segment --file artifacts/chatgpt-atspi.jsonl --json \
  > artifacts/chatgpt-segment.json
```

Observação: o app aparece como `Codex`, com frame interno `ChatGPT`; por isso o
filtro é `--app Codex`. Os arquivos sintéticos de teste ficam em
`tests/fixtures/`. O `artifacts/chatgpt-atspi.jsonl` atual está vazio, e o dump
`artifacts/codex-atspi.jsonl` tem apenas `application` e `frame`, sem texto.

### Se a árvore real não tiver texto

1. Confirme que `org.gnome.desktop.interface toolkit-accessibility` está `true`.
2. Peça ao usuário para reabrir o ChatGPT; a árvore de acessibilidade do
   Chromium/Electron costuma ser registrada na inicialização. Nós não reabrimos
   o app.
3. Rode `dump-atspi` de novo e inspecione `role`, `name`, `text` e
   `child_count` no JSONL. Se só existirem `application`/`frame`, o AT-SPI não
   está expondo o documento.
4. Como fallback de captura, use `postturn-audit audit-clipboard` (texto
   copiado explicitamente pelo usuário). OCR de tela é trabalho futuro.
5. Não presuma que a conversa está vazia: registre a limitação e o dump bruto em
   `artifacts/` para calibração.

## Testes

```bash
python3 -m unittest tests.test_segment -v
ruff check postturn_audit/segment.py tests/test_segment.py
```

A fixture `tests/fixtures/atspi_electron_example.jsonl` é sintética: dois turnos,
labels em inglês, botões de ação e um container de composição. Os demais casos
(labels em português, fallback `article`, streaming, duplicação pai/filho,
linhas fora de ordem, truncamento e nós de UI) são montados em
`tests/test_segment.py` e também são sintéticos.
