---
name: free-llm-v5
description: "Use when installing, running or auditing the free-LLM selector V5 (single file)."
version: 2.1.3
author: falagama-cpu
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [llm, free-models, cron, openrouter, nvidia, cloudflare, nous, gemini, openai-codex, chatgpt, v5]
    related_skills: [council]
prerequisites:
  commands: [hermes, python3]
required_environment_variables:
  - name: OPENROUTER_API_KEY
    prompt: OpenRouter API key
    help: https://openrouter.ai/settings/keys
    optional: true
  - name: NVIDIA_API_KEY
    prompt: NVIDIA NIM API key
    help: https://build.nvidia.com
    optional: true
  - name: NOUS_API_KEY
    prompt: Nous Portal API key
    help: https://portal.nousresearch.com
    optional: true
  - name: CLOUDFLARE_API_TOKEN
    prompt: Cloudflare API token (Workers AI)
    help: https://dash.cloudflare.com/profile/api-tokens
    optional: true
  - name: CLOUDFLARE_ACCOUNT_ID
    prompt: Cloudflare Account ID
    help: https://dash.cloudflare.com
    optional: true
  - name: GOOGLE_API_KEY
    prompt: Google AI Studio API key (Gemini)
    help: https://aistudio.google.com/apikey
    optional: true
---

# Free LLM Selection V5

Um job de cron escolhe **MAIN**, **MoA** (aggregator + reference models) e **3 fallbacks**
somente entre modelos gratuitos de OpenRouter, Nous Portal, Cloudflare Workers AI,
NVIDIA NIM, Google AI Studio e **OpenAI via login ChatGPT**, e grava no `config.yaml` do
perfil (com backup, probe e histórico).

**Arquivo único:** `scripts/hermes-free-model-selector-v5.py` contém a infraestrutura
operacional (ex-V4: fetchers, credenciais, warm-up, probe, persistência, backup,
confiabilidade, restart do gateway) e a seleção por papel. Não depende de nenhum
arquivo da V4 — substitui a skill `free-llm` (V4), removida em 2026-11-26.

**Seleção V5.2 (padrão):** score com benchmark Artificial Analysis + penalidade de
confiabilidade, família canônica entre provedores (a mesma LLM não ocupa dois papéis),
resultado determinístico (não depende da ordem do catálogo) e fallbacks fora do provedor
do MAIN/MOA. Rollback para a seleção V5.1 original: `HERMES_V5_SELECTION=5.1`.

## When to Use

- Instalar/rodar o seletor de LLMs gratuitas num perfil do Hermes.
- Diagnosticar por que uma fonte (ex.: ChatGPT) não entrou na seleção.
- Auditar a seleção (testes offline + golden de paridade).

## Files

- `scripts/hermes-free-model-selector-v5.py` — seletor (entrypoint único).
- `scripts/aa_scores.py`, `scripts/nvidia_official_free.py` — módulos de apoio (mesma pasta).
- `scripts/install.py` — instalador: verifica dependências e chaves, copia os scripts para
  `<perfil>/scripts/` e cria o job `choose-best-free-llm-v5` (avisa se o job V4 ainda existir).
- `scripts/measure_source_overlap.py` — mede a sobreposição de um dataset de benchmark com o pool free.
- `scripts/run_model_selector_v5.py` — wrapper de cron: roda o seletor, salva o log
  completo em `<HERMES_HOME>/model-selector/last_run_v5.log` e imprime só MAIN/MOA/fallbacks.
  Exit codes: `0` ok, `1` seletor não encontrado, `3` seleção não confirmada, `4` bloqueado
  sem auditoria, `124` timeout.
- **Filtro free (trava final):** antes de gravar, cada modelo escolhido (MAIN, MOA, fallbacks,
  refs) precisa ter regra de free conhecida (`_free_reason`) E ter passado no probe nesta
  execução — o probe é o que detecta pago (Google 429 `limit: 0`, Cloudflare 5035). Senão,
  exit `4` sem gravar. `--skip-probe` numa execução real também bloqueia.
- **Trava de auditoria:** sem benchmark da Artificial Analysis atual (API ou cache < 24h) e
  com menos de 5 modelos do pool com nota, o seletor NÃO grava o `config.yaml` e sai com `4`.
  Configure `--failure-deliver` no job para receber o alerta (ex.: `telegram:<chat_id>`).
  Cada execução registra `audit` e as notas `aa` de cada escolha em `history.jsonl`.
- Artificial Analysis: endpoint `/api/v2/language/models/free` (o antigo `/api/v2/data/llms/models`
  devolve 410 desde 04/11/2026); plano grátis = 100 req/dia, ~4 por execução (paginado).
- `scripts/benchlm_scores.py` — segunda fonte (BenchLM.ai, download público `data/leaderboard.json`,
  sem chave, cache 24h). Dá nota a modelos sem AA e entra na média quando os dois têm o modelo
  (peso 0,5 se `supported`, 0,25 se `estimated`). Opcional: se falhar, segue só com a AA.
  A trava conta a cobertura somada, mas exige a AA atual. Licença CC BY-NC 4.0
  ("Data from BenchLM.ai"); uso comercial exige licença da BenchLM.
- `tests/test_v5_unified.py` + `tests/fixtures/pool_20261126.json` — testes offline (43).
- `references/V5_TEST_AUDIT.md` — auditoria de testes, defeitos A1-A13 e correções V5.2.
- `references/V5_*.md` (demais) — documentação histórica do desenho "integrated".
- `references/adding-a-source.md`, `benchmark-sources.md`, `public-publishing.md` — como adicionar
uma fonte, fontes de benchmark avaliadas e checklist de publicação (herdados da V4, valem para a V5).
- `references/V5_TEST_STRATEGY.md` — estratégia de testes unitários, mocks e casos críticos.
- `references/LIVE_V5_2_3_REPORT.md` — resultados da rodada LIVE (bugs B1-B6, v5.2.3 verdict).

## Uso

```bash
# instalar num perfil (Windows: py ...)
python3 scripts/install.py <perfil> --check
python3 scripts/install.py <perfil> [deliver]
# simular (não grava config.yaml)
HERMES_HOME=~/.hermes/profiles/<perfil> python3 scripts/hermes-free-model-selector-v5.py --dry-run
# cron (wrapper)
HERMES_HOME=~/.hermes/profiles/<perfil> python3 scripts/run_model_selector_v5.py
# testes
python3 tests/test_v5_unified.py
```

Agendamento sugerido (Hermes cron, `no_agent`): `0 2,10,18 * * *` (hora local).
Sempre defina `HERMES_HOME` explicitamente — o seletor reescreve o `config.yaml` do perfil
apontado (`model.default`, `moa`, `fallback_providers`) e reinicia o gateway. Sem ele o
padrão é `~/.hermes` (perfil default). `FREE_LLM_V5_SELECTOR` sobrescreve o caminho do seletor.

## Login ChatGPT (OpenAI Codex)

Sem API key: usa o login OAuth do Hermes (`hermes auth add openai-codex`).

- Ordem de busca do token: `auth.json` → `providers.openai-codex` → `credential_pool.openai-codex`
  → Codex CLI (`$CODEX_HOME/auth.json`, padrão `~/.codex/auth.json`).
- `auth.json` é lido como `utf-8-sig` (no Windows pode ter BOM; a V4 descartava o arquivo).
- `hermes auth status` diz "logged in" mesmo com o access token **vencido** (o Hermes renova
  na hora do uso). Se só houver token vencido, a V5 pede ao **próprio Hermes** para renovar
  (`hermes auth refresh openai-codex`, com o `HERMES_HOME` do perfil) e relê — o seletor nunca
  gasta o refresh token sozinho. Desligue com `HERMES_CODEX_REFRESH=0`.
- Disponibilidade vem de `/wham/usage` (não consome cota); cota esgotada → fonte ignorada na rodada.
- O log agora diz o **motivo** quando a fonte é ignorada (ausente, não-JWT, expirado, refresh falhou).

## Auditoria e correção do seletor

Ao transformar um relatório LIVE em patch, primeiro localize os alvos pelo símbolo no arquivo
que será editado; números de linha mudam entre cópias e versões. Use, por exemplo:

```bash
grep -n "def validate_chat_completion\|def filter_preserved_refs\|_ROUND_REJECTED_FAMILIES" \
  scripts/hermes-free-model-selector-v5.py
```

Leia somente os intervalos retornados e os testes associados antes de editar. Para regressões de
probe, cubra explicitamente: `finish_reason=length` com contadores de `usage`, referências
preservadas sem prova nesta rodada, MoA sem referências e família rejeitada que não deve ser
sondada de novo. Não reporte uma correção como concluída sem executar o teste offline relevante;
se a rodada LIVE estiver pendente, registre-a como pendente em vez de inferir aprovação.

## Correções implementadas (V5.2.4)

### B1 — Falso negativo Gemini `finish_reason=length` com `usage=0`
- Em 2026-11-27: `validate_chat_completion()` agora aceita `total_tokens > prompt_tokens` como evidência de geração, evitando rejeição de modelos que truncam mas geram conteúdo.

### B2 — REF não testada preservada sem marcação  
- Em 2026-11-27: `filter_preserved_refs()` agora retorna apenas refs com `_preserved: true` no modelo; refs sem probe são descartadas em vez de usadas como fallback passivo.

### B3 — Aviso MoA ausente quando references vazios
- Em 2026-11-27: função `warn_empty_moa_references()` emitida apenas uma vez por rodada (`_MOA_REFS_WARNED`); avisa quando `count < MOA_REFERENCE_COUNT`.

### B4 — REF reprovado sondado duas vezes
- Em 2026-11-27: bloco `else` após `apply_config` agora chama `warn_empty_moa_references(len(final_moa_refs))` para cobertura completa do caminho quando refs existem.

## Pitfalls

- **Nunca rode com `auth.json` copiado e refresh ligado**: a renovação rotaciona o refresh
  token na cópia e invalida o login original. Em sandbox/testes use `HERMES_CODEX_REFRESH=0`.
- **Modelos Gemini 4.x (neon/carbon/argon) são rejeitados automaticamente** quando fora do free tier (Google limit 0). Isso foi observado na rodada de 28/11/2026: o seletor V5.2.1 tentou gemini-4-neon, gemini-4-carbon e gemini-4-argon, todos rejeitados com `limit 0` e descarte via probe. O seletor então re-selecciona. Anote este padrão ao auditar por que um modelo Gemini sumiu da seleção.
- Antes de mexer em pesos/bônus, meça com o fixture: 100 embaralhamentos devem dar
  1 seleção, 0 modelos repetidos entre papéis e 0 fallbacks no provedor do MAIN
  (`references/V5_TEST_AUDIT.md`, seção 5).
- Variáveis `*_BASE_URL` no ambiente sobrescrevem endpoints; um valor errado (ex.: uma API key
  em `NOUS_BASE_URL`) quebra o probe com `unknown url type`.
- Antes de mexer em pesos/bônus, meça com o fixture: 100 embaralhamentos devem dar
  1 seleção, 0 modelos repetidos entre papéis e 0 fallbacks no provedor do MAIN
  (`references/V5_TEST_AUDIT.md`, seção 5).

## Important

- `not_free` é momentâneo na V5 (`HERMES_NOT_FREE_TTL_S`, padrão 0).
- Nenhuma credencial é gravada na skill.
