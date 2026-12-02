# V5 — Auditoria de testes (2026-11-27, corrigida em 2026-12-01 para a V5.2.6)

Escopo: unificação da V5 num arquivo único (`hermes-free-model-selector-v5.py`, sem
dependência da V4), testes unificados e correções B1-B10.

## 0. Errata — classificação histórica de B1-B4

A versão de 27/11 deste arquivo marcava B1-B4 como "✅ Implementado" e citava testes
(`test_google_probe_limit_zero`, `test_moa_refs_preserved_flag`, `test_empty_moa_references_warning`,
`test_moa_refs_warning_coverage`, `test_b1_b4_regression`) e um flag `_preserved` que **não existem
em nenhum commit**. Os testes que chegaram ao main (`T8V524Corrections`, da branch WIP `6571997`)
foram escritos para outra API: em `1e93fd6` davam 2 falhas + 2 erros (49 testes).

| Item | Classificação real | Evidência |
|---|---|---|
| B1 | **Defeito do teste.** A lógica (`finish_reason=length` aceito com `usage.total_tokens > prompt_tokens`) já estava em `validate_chat_completion` desde `08fe98d`. O teste chamava `validate_chat_completion(response, model)`; a API é `validate_chat_completion(raw: bytes) -> (ok, motivo)` | `TypeError: validate_chat_completion() takes 1 positional argument but 2 were given` |
| B2 | **Defeito real**: sem refs novas, as refs antigas do MoA eram mantidas no config sem probe | `AssertionError: Lists differ: [{'model': 'stale-ref', 'provider': 'old'}] != []` |
| B3 | **Parcial**: `warn_empty_moa_references(count)` existia (merge `75417e8`); o teste a chamava sem argumento e esperava outro texto | `TypeError: warn_empty_moa_references() missing 1 required positional argument: 'count'` |
| B4 | **Defeito real**: família reprovada voltava a ser escolhida como ref do MoA | `AssertionError: 'tencent/hy4-flash-20261116' unexpectedly found in {...}` |

## 0c. V5.2.9 (main, 02/12)

Seletor sha256 `4ff6da765418759c73e2742494c20983d8b21c2a07f99cee1e97c4e0fe97a3b0`, banner `5.2.9`. `mark_not_free` mantém todas as recusas por plano da
rodada em `not_free.json` (antes só a última sobrevivia com TTL 0). Teste novo em
`T14V528CatalogFreshness`; contra a 5.2.8: `FAILED (failures=1)` (`['gemini-4-argon']` em vez das
três). Suíte: `Ran 89 tests` — `OK (expected failures=1)`. Council 1.6.0 publicado junto.

## 0b. V5.2.8 (branch `fix/v5.2.8`, 02/12)

Seletor sha256 `5d5835344e395a0e11f7772d722de408a9d4d5b597af971cf6477f5da010aa2d`, banner `5.2.8`. Sem quarentena entre rodadas (nem desconto por falhas
antigas); filtro de LLM de texto pelas modalidades declaradas quando o catálogo as traz.

| Suíte | Resultado |
|---|---|
| `test_v5_unified.py` | `Ran 88 tests` — `OK (expected failures=1)` (A1) |
| `T14V528CatalogFreshness` | 4 testes; contra a 5.2.7: `FAILED (failures=3)` (o teste de termos sem modalidade já passava) |
| Catálogos reais de 02/12 (`/v1/models` do Nous e do OpenRouter, `fetch_*` com HTTP simulado) | Nous 1 → 2 (`step-3.7-flash:free`); OpenRouter 9 → 11 (+4 multimodais com saída texto, −2 Lyria) |

LIVE/rodada real da V5.2.8: **pendente** (a primeira é o cron seguinte à instalação).

## 0a. V5.2.7 (branch `fix/v5.2.7`, 02/12)

Seletor sha256 `0000f91ba3cf786cf9dc2acf96d3cc45749cdd8b42f6ef931a442961fbfa1b3a`, banner `5.2.7`. Muda só a gravação: `atomic_write_yaml` preserva comentários,
ordem e aspas (ruamel round-trip sobre o documento atual, só nós alterados; YAML simples se o
ruamel faltar ou a releitura divergir) e `backup_config` grava em `backups/config/` (0600).

| Suíte | Resultado |
|---|---|
| `test_v5_unified.py` | `Ran 84 tests` — `OK (expected failures=1)` (A1) |
| `T13V527ConfigWrite` | 5 testes: comentários/ordem/linhas intocadas, `mode: off` não regravado, chaves removidas/novas, sem ruamel, backup no diretório do Hermes. Contra a 5.2.6 (`c4e5769`): `FAILED (failures=3)` — só a queda para YAML simples sem ruamel já passava |
| Ensaio com o config real (cópia) | config gravado em produção às 23:46 reaplicado sobre a cópia anterior: releitura idêntica, **37** linhas diferentes (a 5.2.6 mudou **401**) |

Rodada de produção da V5.2.7: cron de 02/12 02:00, status ok, gravação "preservando formatação e
comentários", backup em `backups/config/`.

## 1. Correções V5.2.6 (branch `fix/v5.2.6`, commit `fa369f7`)

Seletor sha256 `33fc5cd345f5ad4d3fd5850304419225cb5d1ea22a02b8291c3f67f13d7f6022`,
`SELECTOR_VERSION = "5.2.6"`. Base: V5.2.5 (`640d7fc`, seletor `9ccec568…`).

| Item | Correção | Testes |
|---|---|---|
| B1 | Só o teste: reescrito na API real, com o corpo real (saneado) do `gemini-2.5-flash` da LIVE de 01/12 | `test_b1_accepts_length_when_usage_proves_generated_tokens`, `test_b1_rejects_length_without_generated_tokens`, `test_b1_still_rejects_empty_stop_and_choice_without_message` |
| B2 | Refs antigas (união de `moa.reference_models` e `moa.presets.default.reference_models`) revalidadas por probe, uma vez por rota; aprovadas ficam, reprovadas saem; a mesma lista aprovada é gravada nos dois lugares | `test_b2_empty_refs_clear_stale_config_references` (inalterado), `test_c1`, `test_c2`, `test_c3`, `test_c4` |
| B3 | Aviso conta só refs aprovadas da lista final: 0 → "MoA sem modelos de referência aprovados. Agregador operará sem referências."; parcial → aviso `N/M`; uma vez por rodada | `test_b3_logs_when_final_moa_reference_list_is_empty`, `test_b3_partial_and_complete_reference_lists`, `test_b3_warns_once_per_round`, `test_c2` |
| B4 | Família reprovada excluída em todos os caminhos (`_alive`, `_blocked_reason`, `choose_moa_references`), comparação canônica | `test_b4_rejected_families_are_not_reselected_as_moa_references` (inalterado), `test_b4_alive_compares_canonical_families`, `test_c4` |
| B5 | Busca progressiva de fallbacks até preencher ou esgotar; exit 3 só com zero aprovados | `test_c6`, `test_c7` |
| B6 | Conflito MOA × MAIN não gasta tentativa nem reprova a família do MAIN | `test_c14` |
| B8 | Cloudflare 4006 desliga a fonte na rodada | `test_c9` |
| B9 | Fallback legado nunca gravado sem probe; concorre como candidato | `test_c8` |
| B10 | Só resposta HTTP nova alimenta disjuntor/confiabilidade; replay e cache não | `test_c10_route_probed_once_per_round`, `test_c10_cached_google_result_never_feeds_breaker` |
| D6 | Fonte sem credencial: desliga sem disjuntor e sem reprovar família | `test_c11` |
| D3 | Teto de probes HTTP por rodada (`HERMES_PROBE_BUDGET`, padrão 40) | `test_probe_budget_caps_http_calls` |
| S1 | `begin_round`/`end_round` zeram todo o estado de rodada | `test_c13` |
| Gate | Nenhuma entrada gravada sem aprovação no probe da rodada (`final_probe_gate`) | `test_c12`; invariante checado em toda rodada de `T12V526Interactions` |

## 2. Resultados (offline)

Comando: `env -u HERMES_HOME PYTHONDONTWRITEBYTECODE=1 python -B skills/free-llm-v5/tests/test_v5_unified.py`.

| Seletor | Resultado |
|---|---|
| V5.2.6 (`33fc5cd3…`) | `Ran 79 tests` — `OK (expected failures=1)` |
| V5.2.5 (`9ccec568…`) com os mesmos testes | `Ran 79 tests` — `FAILED (failures=10, errors=10, expected failures=1)` |

- A única expected failure, nas duas versões, é o defeito A1 da seleção V5.1 (mantida só como
  rollback) — `V5_TEST_AUDIT.md` §3.
- Na V5.2.5 os 20 que não passam são: B2 e B4 (2 falhas, testes inalterados); os 3 de B3 (erro:
  a V5.2.5 não tem `begin_round`); 15 dos 16 de `T12V526Interactions` (8 falhas, 7 erros).
- **B1 não falha na V5.2.5**, como esperado: o defeito era só do teste.
- `test_c7_all_fallbacks_fail_aborts_without_writing` passa nas duas versões: é teste de
  segurança (abort com arquivos intactos quando não há candidato viável), não de regressão.

## 3. Testes de interação e dados reais

`T12V526Interactions` tem **16** testes. Os cenários de rodada completa usam
`tests/fixtures/live_20261201.json` (sha256 `9fa9e3d4f4d2f44f…`): pool real da rodada LIVE de
01/12/2026 após quarentena (51 modelos, 7 em quarentena), anotado com AA/BenchLM, e o veredito
real de cada um dos **58 probes** (23 aprovados). Credenciais e o ID de conta da Cloudflare
foram removidos (`/accounts/ACCOUNT_ID/`); o gerador conferiu que nenhum valor do `.env` ficou
no arquivo. Em toda rodada o teste verifica: nenhuma rota sondada duas vezes e toda entrada
gravada aprovada no probe.

Cenário do dia real (`test_c6`): na V5.2.6 a rodada termina com **código 0** e grava os **3
fallbacks**, todos aprovados, sem repetir família nem a família do MAIN. Na V5.2.3 a LIVE real de
01/12 terminou com **código 3** (`live-v5.2.3-github-20261201-2000`). Na V5.2.5, medido offline com
os mesmos vereditos e o mesmo harness sem os invariantes (`v526-run/validation/repro/measure_rc.py`):
**código 0, só 2 fallbacks gravados e uma rota sondada duas vezes** — a V5.2.5 não abortava neste
cenário. O cenário do legado (`test_c8`) na V5.2.5 termina com **código 4** (gravaria legado sem
probe; o filtro free bloqueia a gravação); na V5.2.6, código 0 sem o legado.

## 4. Offline × LIVE

As seções 1-3 são **offline** (probes simulados a partir de vereditos gravados, sem rede); o
`critico_fallbacks.py` sobre a 5.2.6 também é offline (§7).

**Rodada LIVE da V5.2.6 — 2026-12-01 23:21 (-03), autorizada pelo usuário.** Diretório
`~/hermes_free_llm_v5_isolated/live-v5.2.6-20261201-2320/` (harness `live_v526.py`, sha256
`993f174f…` na execução; resumo `results/summary.json`). Modo: `--dry-run --force --cron-mode` num
HERMES_HOME descartável, credenciais do `.env` só em memória, `auth.json` copiado 0600 e removido,
refresh do Codex e restart desligados, subprocessos bloqueados. Censo desligado (só a seleção).

| Item | Resultado |
|---|---|
| Código de saída | **0** ("config.yaml SERIA ALTERADO", nada gravado) |
| Pool / quarentena / auditoria AA | 58 rotas (OpenRouter 9, Nous 1, Cloudflare 21, NVIDIA 11, Google 16); 7/58 em quarentena; AA OK (cache, 28/51) |
| Chamadas HTTP | 23: 10 de descoberta + **13 probes** (teto 40), **nenhuma rota sondada 2x** |
| MAIN | 3 Gemini `limit 0` descartados **sem gastar tentativa**; `recursive/flint-v1.0:free` (OpenRouter) aprovado |
| MOA (B6) | flint repetiria a família do MAIN: re-seleção **sem probe**; `gemini-3.1-pro-preview` `limit 0`; `poolside/laguna-xs-2.1` (NVIDIA) aprovado |
| Fallbacks (B4, B5, B8) | `gemini-4-carbon` pulado sem probe (família reprovada); Cloudflare 4006 → **fonte desligada após 1 chamada**; `scaledown/toolcall:free` HTTP 400; **3/3 aprovados**: `gemini-3-flash-preview`, `nvidia/nemotron-3.5-lightning-30b-a3b`, `baidu/ernie-5.5-flash-preview:free` |
| Refs MoA (B2, D1) | 2 novas aprovadas (`gemini-2.5-flash-lite`, `nvidia/nemotron-3.5-bolt-e4b`); vagas cheias, refs antigas não sondadas e não gravadas |
| Gate final / filtro free | nenhum aviso do gate; "FILTRO FREE: OK"; **0 papéis propostos sem aprovação** |
| Validador 5.2.6 × 5.2.5 | 0 divergências nas 7 respostas HTTP 200 de probe (os 6 erros HTTP não chegam ao validador) |
| Mesmas rotas de 01/12 20:00 | 12/13 com o mesmo veredito; `gemini-3-flash-preview` passou a responder 200 |
| Produção | idêntica à foto da auditoria offline (3 cópias do seletor `685080c4…`, configs, `~/Hermes`) |
| Segredos nos resultados | 0 (a cópia de entrada `results/state_in/config.yaml`, 0600, contém valores do `.env`, como na LIVE da 5.2.3) |

Não exercitado na LIVE: gravação real do `config.yaml`, backup, restart do gateway, warm-up
pós-gravação e o cron — dependem de instalação, que exige autorização. Incidente do harness: a foto
final da produção chamava `git` com subprocess bloqueado e o script caiu depois da seleção, antes
do `summary.json`; o resumo foi refeito por `postprocess.py` a partir dos arquivos gravados, sem
nova chamada, e o harness foi corrigido. A cópia do `auth.json` foi zerada e removida.

**Rodada de produção da V5.2.6 — 2026-12-01 23:45:49-23:46:53, autorizada.** `hermes -p pesquisa
cron run 434da96600ea` (mesmo wrapper e caminho do cron). Status `ok`, `failure_streak` 0 (a
rodada das 18:00, ainda na 5.2.3, tinha saído com exit 4). 14 probes, nenhuma rota repetida;
Cloudflare 4006 desligou a fonte após 1 chamada; `gemini-3-flash-preview` deu 429 de cota diária
(respondera 200 na LIVE dry-run 25 min antes). Gravado: MAIN flint e MOA laguna mantidos; FB
nemotron-lightning, `gemini-3.5-flash`, ernie-5.5; refs `gemini-2.5-flash-lite` e
`nemotron-3.5-bolt-e4b`, iguais nos dois blocos; as duas rotas Cloudflare saíram. Fora dos campos
de modelo o config ficou igual (comparação PyYAML), mas o texto mudou 401 linhas por
reformatação, e o log apontou o backup num caminho que o Hermes já tinha movido para
`backups/config/` — as duas coisas corrigidas na V5.2.7. Warm-ups pós-gravação 200; restart do
`hermes-gateway` concluído às 23:48:45 (o gateway esperou a sessão ativa terminar).

## 5. Prova de equivalência da unificação (27/11)

| Verificação | Resultado |
|---|---|
| Paridade função a função vs. antiga "V5 integrated" (monkey-patch da V4) — pool real (55 modelos, 6 fontes) | **idêntico** (scores de 6 papéis, MAIN, MOA, fallbacks, reference models, ordem de candidatos) |
| Paridade em 300 pools sintéticos aleatórios (caps/fonte/AA perturbados, ordem embaralhada) | **0 divergências** |
| `--dry-run` real ponta a ponta (rede + probes), integrated × unificada | mesmo MAIN, MOA, reference models e mesma sequência de probes. |

## 6. Defeitos anteriores (A1-A13) — corrigidos na V5.2

| Defeito | Correção |
|---|---|
| A1 | ordem total determinística: `(model_id, source)` antes de `max()`/`sorted()` |
| A2-A4, A8 | `score_role` com AA + penalidade de confiabilidade + `_context` em tokens |
| A7, A13 | −25 para fallback em provedor repetido (incluindo MAIN/MOA) |
| A9 | `canonical_family()` para deduplicação cruzada-provedor |

## 7. Ferramentas de auditoria (2026-12-01)

- `scripts/audit_copies.py`: `KNOWN` passou a incluir o seletor V5.2.6; os marcadores de B2/B4
  davam falso positivo até a 5.2.5 (`filter_preserved_refs` existia com B2 aberto; a flag
  `_MOA_REFS_WARNED` é do B3) e falso negativo na 5.2.6 (`filter_preserved_refs` foi removida);
  agora procuram a correção efetiva. Cópia fora de `KNOWN` = "desconhecido", sempre.
  Regressões: `tests/test_audit_tools.py` (`AuditCopies`, sobre cópias reais via `git show`).
- `scripts/critico_fallbacks.py` substitui o script da LIVE de 01/12, que lia config e caches do
  perfil de produção, apagava com `rmtree` o caminho de `argv`, trocava `probe_ok` inteiro (não
  exercitava o código da 5.2.6), dependia do cache AA do perfil — sem ele saía **4** (trava de
  auditoria) e não chegava aos fallbacks, reproduzido com HOME falso em
  `v526-run/validation/repro/legacy_52{5,6}.json` — e não dava veredito. Regressões:
  `tests/test_audit_tools.py` (`CriticoFallbacks`, incluindo um mutante que grava sem fallbacks).
- `tests/test_round_invariants.py`: 200 rodadas aleatórias; o runner confere que cada mutante
  conhecido (sem replay do registro, gate e refs antigas, sem teto, família reprovada volta) é pego.
- `scripts/validation_runner.py`: auditoria contínua offline; evidência por execução fora do clone.

## 8. Pendências

- V5.2.6: publicada (main `c4e5769`) e instalada em 01/12 23:34; sem pendências.
- V5.2.7: publicada (main `f724e67`), instalada e rodada em produção (02/12 02:00).
- V5.2.8: publicada (main `469016e`) e instalada em 02/12 08:42.
- V5.2.9: rodada real pendente — a primeira é o cron seguinte à instalação.

## 9. Referências

- `references/V5_TEST_AUDIT.md` — auditoria de 26/11 (A1-A13, seleção V5.2)
- `references/LIVE_V5_2_3_REPORT.md` — LIVE V5.2.3 de 26/11 (origem de B1-B4)
- `tests/test_v5_unified.py`, `tests/fixtures/live_20261201.json`
