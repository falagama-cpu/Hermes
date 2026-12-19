# Auditoria do pool contra os catálogos ao vivo

Objetivo: dizer se `<perfil>/model-selector/catalog.json` (pool da última rodada) reflete o que
cada provedor oferece de graça agora, e se o seletor está jogando fora informação que o próprio
catálogo já traz.

## Como rodar

Um único `python3 - <<'PY'` que lê `<perfil>/.env` em dict (nunca imprime valores — só
`{k: bool(v)}`), consulta cada endpoint e compara com `{m['model'] for m in catalog['models']
if m['source']==fonte}`. Imprima por fonte: total ao vivo, total no pool, `ao vivo − pool`,
`pool − ao vivo`. As chaves gerenciadas pelo Hermes não chegam ao `terminal` pelo ambiente;
ler o `.env` do perfil é o mesmo que o seletor faz no cron.

| Fonte | Endpoint | O que é "free" |
|---|---|---|
| OpenRouter | `GET https://openrouter.ai/api/v1/models` (sem chave) | sufixo `:free` ou pricing prompt=completion=`"0"`; filtrar por `architecture.output_modalities == ['text']` |
| Nous | `GET https://inference-api.nousresearch.com/v1/models` (Bearer) | sufixo `:free` |
| Cloudflare | `GET .../accounts/<id>/ai/models/search?task=Text%20Generation&per_page=200` (Bearer) | sem a property `require_workers_paid` |
| NVIDIA | `GET https://integrate.api.nvidia.com/v1/models` (Bearer) + badge "Free Endpoint" em `build.nvidia.com/models` | badge oficial ∩ probe |
| Google | `GET .../v1beta/models?pageSize=200&key=` | só o probe decide (`limit 0` = pago) |

## Armadilhas por provedor

- **Cloudflare:** `properties[].property_id == "require_workers_paid"` marca exatamente os modelos
  que respondem 403/5035 no plano Free. A property `price` existe em quase todos (inclusive nos
  gratuitos) e NÃO indica pago. Filtrar `require_workers_paid` no fetch evita gastar probe e
  tentativa de MAIN com eles. `planned_deprecation_date` avisa modelo que vai sair.
- **NVIDIA — badge:** `build.nvidia.com/models` vem com SSR parcial: o número de cards varia
  entre fetches (0, 15, 32…). Ao interpretar, use a chave `is_free_endpoint` de
  `parse_official_catalog`. Uma intersecção badge ∩ probe com página parcial derruba modelos bons
  (inclusive o MoA vigente) — compare a lista do fetch com o cache
  `nvidia_official_catalog.json` antes de concluir que um modelo perdeu o badge.
- **NVIDIA — seed:** `DEFAULT_NVIDIA_FREE_MODELS` usa slugs do site (`z-ai/glm-5-3-flash`); a API
  devolve `z-ai/glm-5.3-flash`, e `normalize()` troca `_` por `-` mas não `.`, então o modelo
  não casa com a seed e cai do pool no primeiro timeout. Confira também entradas da seed que já
  não existem no `/models`. O `/models` também oscila entre chamadas (22 vs 33 IDs): ausência
  num fetch não prova remoção.
- **Google:** o `/models` lista modelos com `generateContent` que dão 404 no probe e vários
  Gemini de nota alta que são sempre `limit 0` nesta chave; eles lideram o ranking pela nota AA
  em toda rodada (sem quarentena entre rodadas). Os 404/503 vizinhos gastam tentativa.
- **OpenRouter:** `openrouter/free` é um roteador (modelo variável) e aliases `~…-latest`
  apontam para um modelo concreto sem dizer qual (`canonical_slug` do alias é o próprio alias).
  A partir da V5.2.10 o fetch os tira do pool. Para identificar a mesma LLM entre provedores,
  `hugging_face_id` do catálogo OpenRouter (ex.: `nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16`)
  casa com o ID NVIDIA/Cloudflare com sufixo de tamanho — útil para validar `canonical_family`.

## Saída esperada para o usuário

Tabela fonte × (pool, ao vivo, divergências), seguida da lista de inconsistências de código com
local (`função`/linha) e efeito observado no log, e um plano de correção em fases pequenas com
o teste offline que cobre cada uma. Não aplique sem confirmação.
