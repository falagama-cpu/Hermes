---
name: free-llm-v5
description: "Use when installing, running or auditing the free-LLM selector V5 (single file)."
version: 2.2.0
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
- `tests/test_v5_unified.py` + `tests/fixtures/pool_20261126.json` — testes offline (59; 1 expected failure; em 1e93fd6 as 4 de `T8V524Corrections`
  falham — ver B3/B4 abaixo). `T11SourceBreaker` cobre o
  disjuntor: unidade do `probe_ok` e rodadas completas em `--dry-run` (pane do Google, Gemini pagos,
  tudo fora do ar = exit 3). No seletor sem disjuntor as duas primeiras abortam com exit 3.
- `references/V5_TEST_AUDIT.md` — auditoria de testes, defeitos A1-A13 e correções V5.2.
- `references/V5_*.md` (demais) — documentação histórica do desenho "integrated".
- `references/adding-a-source.md`, `benchmark-sources.md`, `public-publishing.md` — como adicionar
uma fonte, fontes de benchmark avaliadas e checklist de publicação (herdados da V4, valem para a V5).
- `references/V5_TEST_STRATEGY.md` — estratégia de testes unitários, mocks e casos críticos.
- `references/LIVE_V5_2_3_REPORT.md` — resultados da rodada LIVE (bugs B1-B6, v5.2.3 verdict).
- `scripts/audit_copies.py` — auditoria SOMENTE LEITURA entre máquinas: acha as cópias do
  seletor (skill e `<perfil>/scripts/` de cada perfil, clone git), mostra sha256 e quais
  correções existem (B1-B4, A14, disjuntor), compara com o GitHub main, estado do git
  (não enviados/não commitados), cron, último log e chaves presentes (nunca valores).
  `python3 scripts/audit_copies.py [--repo CLONE] [--tests] [--json out.json]`.
  Atualize o dicionário `KNOWN` com o sha256 de cada versão publicada.
  Para entregar a uma máquina só-CLI do usuário: mande o arquivo como bloco
  `cat > arquivo.py <<'EOF' ... EOF` em texto puro + o `sha256sum` esperado, e diga para colar
  no shell (não no chat do Hermes). Colado no chat, o markdown come os `__` (`__name__` vira
  `name`, `__doc__` vira `doc`). Para patches grandes, mande `git format-patch` em gzip+base64
  dentro de um heredoc, com a conferência `sha256sum -c` e `git am` numa branch nova.

## Instalar / atualizar a skill a partir do GitHub

Fonte canônica: `github.com/falagama-cpu/Hermes`, pasta `skills/` (`council` e `free-llm-v5`).

1. `council` NÃO é só .md: tem `council.py`, `council.sh`, `pool.py`, `personas/`, `pyproject.toml`.
   `hermes skills install <raw-url>/SKILL.md` baixa só o SKILL.md + `references/` e deixa a skill
   inutilizável. Instale as duas skills do mesmo jeito (cópia da pasta inteira do clone, passo 2)
   e confira com `ls` que os scripts vieram.
2. `free-llm-v5` é BLOQUEADA pelo `hermes skills install` (veredito DANGEROUS; `--force` não
   passa por cima): o scanner casa padrões textuais (leitura de variáveis de ambiente,
   subprocessos, um print de instrução de instalação do Hermes) e não entende o código. São
   falsos positivos — o código só fala com os provedores e roda `hermes auth refresh` e o
   restart do gateway via systemd. Instale copiando, com a pasta antiga movida para backup:
   ```bash
   mkdir -p ~/.hermes/backups/skills
   mv ~/.hermes/skills/free-llm-v5 ~/.hermes/backups/skills/free-llm-v5-$(date +%Y%m%d-%H%M%S)
   git clone -q --depth 1 https://github.com/falagama-cpu/Hermes.git $TMPDIR/Hermes
   cp -a $TMPDIR/Hermes/skills/free-llm-v5 ~/.hermes/skills/
   diff -rq $TMPDIR/Hermes/skills/free-llm-v5 ~/.hermes/skills/free-llm-v5   # deve ser vazio
   python3 ~/.hermes/skills/free-llm-v5/tests/test_v5_unified.py                # OK esperado
   ```
3. Antes de dizer que a skill "já está instalada", compare a cópia local com o repo
   (`diff` do SKILL.md, presença de `references/` e `tests/`): a cópia local costuma ser uma
   versão antiga, e `hermes skills list` mostrar `enabled` não prova que é a atual.
4. Instalar a skill NÃO cria o cron — isso é `install.py` (seção Uso). Confirme com o
   usuário antes de rodar sem `--check`: o job reescreve `config.yaml` e reinicia o gateway.

## Chaves de API (quando o usuário manda uma no chat)

Grave em `<perfil>/.env` com backup, substituindo a linha existente, sem ecoar o valor;
depois valide na API do provedor e rode `install.py <perfil> --check` + `--dry-run` para ver
se a fonte realmente entrou na seleção. Avise que a chave ficou no histórico da conversa.

| Variável | Validação | Observação |
|---|---|---|
| `ARTIFICIAL_ANALYSIS_API_KEY` | `GET https://artificialanalysis.ai/api/v2/language/models/free`, header `x-api-key` → 200 | Sem ela (ou cache < 24h) a trava de auditoria sai com exit 4 e nada é gravado. |
| `NOUS_API_KEY` | `GET https://inference-api.nousresearch.com/v1/models`, `Bearer` → 200 | Chave válida não garante fonte ativa: poucos modelos são free e podem reprovar no probe. |
| `CLOUDFLARE_API_TOKEN` | `GET .../client/v4/user/tokens/verify` → `status: active` | O `result.id` dessa resposta é o ID do TOKEN, não da conta — não use como Account ID. |
| `CLOUDFLARE_ACCOUNT_ID` | `GET .../accounts/<id>/ai/models/search?per_page=3` com o token → `success: true` | Token de Workers AI normalmente não lista `/accounts` nem `/memberships`; peça ao usuário (painel → Account ID, 32 hex, ou o trecho após `dash.cloudflare.com/` na URL). Não é segredo. Um snippet Terraform do token não contém o Account ID. Muitos `@cf/*` dão 403 no plano Free — o seletor descarta sozinho. |
| `GOOGLE_API_KEY` | `GET https://generativelanguage.googleapis.com/v1beta/models?key=<k>` → lista | Chave válida ≠ fonte utilizável: a maioria dos Gemini de nota alta é paga (`limit 0`) ou dá 503/timeout. Sem o disjuntor (seção abaixo) isso aborta a rodada com exit 3. |

Para triagem rápida de um dry-run: `grep -E "AUDITORIA|desligada|não é free|reprovado no probe|ABORTADA|RESULTADO|  → " dry.log`.
Para isolar o efeito de UMA fonte, rode o dry-run com a variável vazia no ambiente
(`GOOGLE_API_KEY= HERMES_HOME=... python3 ... --dry-run`): o seletor só carrega do `.env`
variáveis que ainda não existem no ambiente, então a vazia vence sem editar o `.env`.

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

### B3/B4 — aviso de MoA sem references / REF sondado duas vezes
- B3: `warn_empty_moa_references(count)` + `_MOA_REFS_WARNED` entraram no merge 75417e8
  (avisa uma vez por rodada quando há menos refs que `MOA_REFERENCE_COUNT`).
- B4: sem correção no código. Os testes `T8V524Corrections` vieram da branch WIP e foram
  escritos para outra API: em 1e93fd6, B1 e B3 dão TypeError (assinatura diferente) e B2/B4
  falham por comportamento. Não afirme B1-B4 como cobertos por teste até essa classe passar.
- `SELECTOR_VERSION` ficou `"5.2.3"` nos commits "V5.2.4" (só a 5.2.5 atualizou o banner) —
  identifique a cópia pelo sha256/recursos presentes (`scripts/audit_copies.py`), não pelo banner.

## Disjuntor por fonte (V5.2.5)

- Após `HERMES_SOURCE_FAIL_LIMIT` (padrão 2) falhas REAIS no probe na mesma rodada (503, timeout,
  cota 429, corpo inválido), a fonte sai da re-seleção de MAIN/MOA/fallbacks/refs e o seletor segue
  com os outros provedores. Fontes com disjuntor: `HERMES_BREAKER_SOURCES` (padrão `google`).
- Reprovação por "não é free" (Google `limit 0`, Cloudflare 5035) não conta para o disjuntor nem
  gasta tentativa do papel (log: "não é free — descartado sem gastar tentativa").
- MOA não pode ser uma família já reprovada como MAIN na rodada.
- Motivo: sem isso, com `GOOGLE_API_KEY` os Gemini (nota AA alta, quase todos pagos/503/timeout)
  esgotavam as 8 tentativas e a rodada abortava com exit 3 em toda execução.
- O cron roda a cópia em `<perfil>/scripts/`: após editar o seletor na skill, copie para lá
  (ou rode `install.py` de novo), senão o cron continua com a versão antiga.

## Pitfalls

- **Nunca rode com `auth.json` copiado e refresh ligado**: a renovação rotaciona o refresh
  token na cópia e invalida o login original. Em sandbox/testes use `HERMES_CODEX_REFRESH=0`.
- **"O probe descarta o pago e re-seleciona" não garante seleção**: é verdade que pago nunca é
  gravado, mas sem o disjuntor cada reprovação (inclusive Gemini `limit 0`) gasta 1 das
  `PROBE_MAX_ATTEMPTS`=8 do papel; com o Google ativo os Gemini (nota alta) são tentados
  primeiro e a rodada aborta com exit 3 — config preservado, mas nunca atualizado. Ao revisar
  explicações de outro agente sobre o seletor, confira isso e o item abaixo no código.
- **429 do Google com limite > 0 marca só AQUELE modelo** (`quota_exhausted`, cache por
  model_id) — não ignora a fonte; os demais Gemini continuam sendo sondados. Desligar a fonte
  inteira é o disjuntor da V5.2.5.
- Antes de mexer em pesos/bônus, meça com o fixture: 100 embaralhamentos devem dar
  1 seleção, 0 modelos repetidos entre papéis e 0 fallbacks no provedor do MAIN
  (`references/V5_TEST_AUDIT.md`, seção 5).
- Variáveis `*_BASE_URL` no ambiente sobrescrevem endpoints; um valor errado (ex.: uma API key
  em `NOUS_BASE_URL`) quebra o probe com `unknown url type`.
- Editar esta skill localmente a faz divergir do repo do usuário; reinstalar do GitHub
  sobrescreve as edições — leve mudanças duradouras ao repo.
- **Gateway fora do systemd**: se o gateway roda manualmente (`gateway run --idle-exit`), o
  restart do seletor falha ("Unit hermes-gateway.service not found") e o gateway segue com o
  config antigo. Confira `hermes gateway status`; não mate o processo de dentro de uma sessão
  que pode estar ligada a ele — avise o usuário ou sugira `hermes gateway install`.
- **Execução real**: faça backup do `config.yaml`, rode o wrapper
  (`HERMES_HOME=... python3 <perfil>/scripts/run_model_selector_v5.py`) e compare antes/depois
  com yaml. Menos de 3 fallbacks é normal quando o pool reprova (Nous 400, Cloudflare 403 Free).

## Important

- `not_free` é momentâneo na V5 (`HERMES_NOT_FREE_TTL_S`, padrão 0).
- Nenhuma credencial é gravada na skill.
