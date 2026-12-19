---
name: free-llm-v5
description: "Use when running or auditing the free-LLM selector V5."
version: 2.7.0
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
- Auditar quais modelos estão ativos no perfil (`config.yaml` + `last_run_v5.log`).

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
- **Barreira final (V5.2.6, `final_probe_gate`):** depois do filtro free, o config que SERIA
  gravado é varrido inteiro (`_selector_entries`: `model.default`, `moa.aggregator`,
  `moa.reference_models`, `moa.presets.default` aggregator/refs, `auxiliary.moa_aggregator`/
  `moa_reference`, `fallback_providers`). Cada entrada precisa resolver para uma rota do pool
  APROVADA no probe desta rodada; senão exit `4` sem gravar (em `--dry-run` só avisa).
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
- `tests/test_v5_unified.py` + `tests/fixtures/pool_20261126.json` + `tests/fixtures/live_20261201.json`
  — testes offline, sem rede (V5.2.10: 107, todos passam; a única expected failure é o defeito A1
  da seleção V5.1, mantida só como rollback). `T8V524Corrections` cobre B1-B4 na API real;
  `T11SourceBreaker` cobre o disjuntor (pane do Google, Gemini pagos, tudo fora do ar = exit 3);
  `T12V526Interactions` (16) cobre B2-B10 e suas interações sobre o dia real de 01/12/2026;
  `T13V527ConfigWrite` (5) cobre a gravação que preserva o documento e o backup;
  `T14V528CatalogFreshness` (5) cobre o fim da quarentena entre rodadas, o filtro por modalidade e
  as recusas por plano da rodada em `not_free.json`.
  Teste offline não é validação LIVE: a LIVE da V5.2.6 (dry-run, 01/12 23:21) e a rodada de
  produção da V5.2.6 (01/12 23:46) estão em `references/V5_TEST_AUDIT_20261127.md` §4.
- `tests/test_round_invariants.py` — 200 rodadas completas com resultados de probe sorteados
  (sementes fixas; `SEED=n` reproduz uma): nada gravado sem aprovação, nenhuma rota sondada 2x,
  teto de probes, abort sem tocar o estado, família reprovada nunca gravada, uma família por papel.
- `tests/test_audit_tools.py` — testes de `audit_copies.py`, `critico_fallbacks.py` e do runner.
  Dois deles leem versões antigas do seletor no histórico git: rode no clone do repositório; numa
  cópia instalada (sem `.git`) eles falham com "histórico git indisponível" — use ali
  `test_v5_unified.py` e `test_round_invariants.py`.
- `scripts/critico_fallbacks.py` — teste crítico offline: execução real (`--cron-mode`) com só
  MAIN e MOA aprovados; exige exit 3 e estado do HOME intacto. Usa o `probe_ok` real (só a camada
  HTTP é falsa), pool do fixture, HOME temporário próprio; não lê perfis do Hermes.
- `scripts/validation_runner.py` — auditoria contínua OFFLINE: roda as verificações (ambiente,
  compilação, suítes, invariantes, mutantes, ferramentas, comparação com a V5.2.5, docs, produção
  intocada), reutiliza só o que não mudou, registra falhas com ID estável e gera
  `FINAL_REPORT.md` + `state.json` no `--state-dir` (fora de `~/.hermes`). LIVE, instalação e
  push ficam sempre BLOCKED; `--live-evidence DIR` confere uma LIVE feita com autorização (aí a
  etapa LIVE fica SKIPPED com justificativa, nunca PASS). `python3 scripts/validation_runner.py --state-dir DIR [--list]`.
- `references/V5_TEST_AUDIT.md` — auditoria de testes, defeitos A1-A13 e correções V5.2.
- `references/V5_TEST_AUDIT_20261127.md` — classificação corrigida de B1-B4 e evidências da V5.2.6.
- `references/V5_*.md` (demais) — documentação histórica do desenho "integrated".
- `references/adding-a-source.md`, `benchmark-sources.md`, `public-publishing.md` — como adicionar
uma fonte, fontes de benchmark avaliadas e checklist de publicação (herdados da V4, valem para a V5).
- `references/V5_TEST_STRATEGY.md` — estratégia de testes unitários, mocks e casos críticos.
- `references/provider-catalog-audit.md` — conferir o pool do seletor contra os catálogos ao vivo
  de cada provedor (campos que indicam pago, divergências de ID, armadilhas por provedor).
- `references/LIVE_V5_2_3_REPORT.md` — rodada LIVE V5.2.3 de 26/11 (bugs B1-B4); a seção
  "Status 2026-11-27" é histórica e tem errata no próprio arquivo.
- `references/live-audit-procedure.md` — passo a passo da rodada LIVE isolada: alvo por sha,
  harness, teste crítico offline sem dry-run, testes do commit, atribuição de mudanças em produção.
- `references/continuous-validation.md` — `scripts/validation_runner.py` (branch V5.2.6+): auditoria
  offline contínua com reuso por fingerprint, registro de falhas, sandbox sem rede, mutantes,
  comparação com a versão anterior e relatório único; LIVE/push sempre BLOCKED.
- `scripts/audit_copies.py` — auditoria SOMENTE LEITURA entre máquinas: acha as cópias do
  seletor (skill e `<perfil>/scripts/` de cada perfil, clone git), mostra sha256 e quais
  correções existem (B1-B4, A14, disjuntor), compara com o GitHub main, estado do git
  (não enviados/não commitados), cron, último log e chaves presentes (nunca valores).
  `python3 scripts/audit_copies.py [--repo CLONE] [--tests] [--json out.json]`.
  Atualize o dicionário `KNOWN` com o sha256 de cada versão publicada. Só o sha256 identifica a
  versão: uma cópia fora de `KNOWN` aparece como "desconhecido" mesmo com todos os marcadores.
  Os marcadores B2/B4 procuram a correção efetiva da 5.2.6 (`legacy_ref_candidates`,
  `family_rejected`); até a 5.2.5 eles aparecem ausentes, como de fato estavam.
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
| `CLOUDFLARE_ACCOUNT_ID` | `GET .../accounts/<id>/ai/models/search?per_page=3` com o token → `success: true` | Token de Workers AI normalmente não lista `/accounts` nem `/memberships`; peça ao usuário (painel → Account ID, 32 hex, ou o trecho após `dash.cloudflare.com/` na URL). Não é segredo. Um snippet Terraform do token não contém o Account ID. Muitos `@cf/*` dão 403 no plano Free — desde a V5.2.10 os que o catálogo marca `require_workers_paid` saem no fetch, sem probe; os demais 5035 são descartados no probe sem gastar tentativa. |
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
grep -n "def validate_chat_completion\|def select_moa_references\|def select_fallbacks\|def final_probe_gate\|_ROUND_REJECTED_FAMILIES" \
  scripts/hermes-free-model-selector-v5.py
```

Fluxo de patch (o usuário exige uma fase por vez, com OK entre fases):

1. Edite no clone git `/home/fabio/Hermes/skills/free-llm-v5` numa branch própria (a cópia da
   skill no perfil não tem `.git`). Confira antes que o sha do repo = sha das cópias instaladas.
2. TDD: escreva a classe de teste `T<N>V<versão><Tema>` no fim de `tests/test_v5_unified.py`,
   rode só ela (`HERMES_HOME=$TMPDIR/x python3 -m unittest tests.test_v5_unified.<Classe>`) e
   confirme o RED antes de corrigir. Mock de fetch: `mock.patch.dict(os.environ, {chaves})` +
   `mock.patch.object(sel, "http_json", return_value=...)`; de probe HTTP: trocar
   `sel.urllib.request.urlopen` por função que levanta `HTTPError` com o corpo real.
3. GREEN → suíte completa + `test_round_invariants.py` (+ `test_audit_tools.py` no clone).
4. Valide ao vivo SÓ LEITURA quando a fase mexe em fetch/família: importe o seletor, carregue
   as chaves do `.env` do perfil em `os.environ` e chame `fetch_<fonte>()` / `canonical_family`
   sobre o catálogo — sem probe e sem gravar.
5. Commit; instale nas TRÊS cópias (`<repo>`, `<perfil>/scripts/`, `<perfil>/skills/data-science/
   free-llm-v5/scripts/` + o teste) com backup em `<perfil>/backups/free-llm-v5/<ts>/` +
   `SHA256SUMS`; confira sha igual nas três e rode a suíte na cópia instalada. Sem push.
6. Relate: o que mudou, RED/GREEN, contagem de testes, commit, sha, backup, próxima fase.

Leia somente os intervalos retornados e os testes associados antes de editar. Para regressões de
probe, cubra explicitamente: `finish_reason=length` com contadores de `usage`, referências
preservadas sem prova nesta rodada, MoA sem referências e família rejeitada que não deve ser
sondada de novo. Não reporte uma correção como concluída sem executar o teste offline relevante;
se a rodada LIVE estiver pendente, registre-a como pendente em vez de inferir aprovação.

## Diagnóstico de abort exit 3 (nenhum MAIN aprovado)

1. `grep -nE "reprovado no probe|descartado sem gastar|NÃO-FREE|desligada|ABORTADA" <perfil>/model-selector/last_run_v5.log`
   e monte a tabela tentativa → modelo → motivo (HTTP/timeout/5035). Separe falha do MODELO
   (503, 404, timeout, 429 upstream) de recusa de PLANO (5035, `limit 0`) — só a primeira deveria
   gastar tentativa.
2. Procure a mesma LLM tentada duas vezes sob nomes diferentes (ex.: `z-ai/glm-5.3:free` e
   `@cf/zai-org/glm-5.3`): teste `canonical_family` importando o seletor
   (`importlib.util.spec_from_file_location`, com `HERMES_HOME` apontando para um dir temporário).
   Até a V5.2.9 ele não unia `zai-org`×`z-ai` nem sufixo MoE (`-120b-a12b`, `-30b-a3b`) e o pool
   tinha rotas flutuantes (`~…-latest`, `openrouter/free`) — a mesma LLM ocupava dois papéis.
   Corrigido na V5.2.10 (seção abaixo); numa cópia antiga confira pelo sha256.
3. Conte no `selector.log` as recusas recorrentes (`grep -h "Workers Free plan" | sort | uniq -c`,
   idem `limit 0`): o mesmo modelo recusado em dezenas de rodadas é pago, não transitório.
4. Compare o pool (`model-selector/catalog.json`) com os catálogos ao vivo — receita em
   `references/provider-catalog-audit.md`.
5. Rode `tests/test_v5_unified.py` com `HERMES_HOME` temporário; suíte verde não prova nada sobre
   os itens 1-3 se não houver teste para eles. Relate e proponha patch por fase; não edite o
   seletor nem o config sem o OK do usuário.

## Histórico B1-B4 (corrigido na V5.2.6)

A versão anterior desta seção (e `V5_TEST_AUDIT_20261127.md`) dava B1-B4 como "implementados" e
citava testes e um flag `_preserved` que não existiam em nenhum commit. Estado real:

- **B1 — defeito do TESTE, não do seletor.** A aceitação de `finish_reason=length` com
  `usage.total_tokens > prompt_tokens` está em `validate_chat_completion` desde `08fe98d` (V5.2.4).
  O teste vindo da branch WIP chamava `validate_chat_completion(response, model)`; a API real é
  `validate_chat_completion(raw: bytes) -> (ok, motivo)` → `TypeError`. Reescrito na V5.2.6 com o
  corpo real (saneado) do `gemini-2.5-flash` da LIVE de 01/12; passa na 5.2.5 e na 5.2.6.
- **B2 — defeito real** (refs antigas do MoA gravadas sem probe). Corrigido na V5.2.6 (abaixo).
- **B3 — parcial em `1e93fd6`:** `warn_empty_moa_references(count)` existia, mas o teste WIP a
  chamava sem argumento (`TypeError`) e esperava outro texto. Aviso e testes corrigidos na V5.2.6.
- **B4 — defeito real:** família reprovada voltava como ref do MoA. Corrigido na V5.2.6.
- `SELECTOR_VERSION` ficou `"5.2.3"` nos commits "V5.2.4"; identifique cópias pelo sha256.

## Correções V5.2.10 (seletor `75facdcfd92b6303…`, banner `5.2.10`; branch `fix/free-llm-v5.2.10` no repo `/home/fabio/Hermes`, uma fase por commit)

- **Fase 1:** 5035 da Cloudflare grava `not_free=True` no resultado do probe (não gasta tentativa).
  Teste `T15V5210CloudflarePaid`.
- **Fase 2:** `fetch_cloudflare` descarta `require_workers_paid` (`_cf_requires_paid`, valor vem como
  string `"true"`) antes do probe e loga a lista; `HERMES_CF_SKIP_PAID=0` desliga. `T16…`.
- **Fase 3:** `canonical_family` tira `~`, mapeia publisher (`_PUBLISHER_ALIASES`: `zai-org`→`z-ai`,
  `deepseek-ai`→`deepseek`, `minimaxai`→`minimax`, `mistralai`→`mistral`, `stepfun-ai`→`stepfun`) e
  remove só sufixo MoE final (`_SIZE_SUFFIX_RE` `-NNb-aNb`); tamanho denso (`gpt-oss-120b`×`-20b`) e
  no meio do id ficam distintos. `fetch_openrouter` tira rotas flutuantes (`~…`, `openrouter/free`;
  `HERMES_OR_KEEP_FLOATING=1` mantém). Rota paga vai para `_ROUND_PAID_ROUTES` (fonte, model_id) e
  NÃO mata a família: `_alive`/`_blocked_reason` excluem só a rota, os 4 laços (MAIN, MOA,
  fallbacks, refs) usam `_route_level_failure()`, e o laço de fallbacks conta rota paga como
  progresso. `T17…`; uma asserção antiga de `T2Modes` mudou de string esperada (intencional).
- **Fase 4:** seed NVIDIA (`DEFAULT_NVIDIA_FREE_MODELS`) refeita do catálogo oficial de 19/12/2026
  (14 LLMs de chat com badge Free Endpoint e ID resolvido no `/models`, forma da API com ponto) e
  comparada por `_nv_id_key()` (`-`, `_`, `.` equivalentes) no discovery (transiente mantido), no
  log "fora da seed" e no modo rígido. Antes, `z-ai/glm-5-3-flash` (slug do site) nunca casava com
  `z-ai/glm-5.3-flash` (API) e o modelo saía do pool após UM timeout. A seed não concede
  gratuidade (isso é badge + probe). `fastino/gliner2-pii` fica fora: o `classify_modality` do
  módulo o marca `text_chat`, mas é extrator de PII. `T18…`.
- **Fase 5:** `SELECTOR_VERSION = "5.2.10"`, sha `75facdcf…` em `KNOWN` (`audit_copies.py`),
  esta seção, `--dry-run` LIVE no perfil.
- Variáveis novas: `HERMES_CF_SKIP_PAID` (padrão `1`), `HERMES_OR_KEEP_FLOATING` (padrão `0`).
- Testes: 107 em `test_v5_unified.py` (89 → +18: T15 2, T16 3, T17 7, T18 6), invariantes e
  `test_audit_tools.py` (19) verdes.

## Correções V5.2.9 (seletor `4ff6da765418759c…`, banner `5.2.9`)

- **`not_free.json` guarda todas as recusas por plano da rodada.** Com `NOT_FREE_TTL_S=0`, cada
  `mark_not_free` descartava as anteriores e o arquivo ficava só com a última (na rodada de 02/12
  02:00 sobrou `gemini-3.1-pro-preview`; `gemini-4-neon/carbon/argon` se perderam). O seletor não
  depende disso, mas o council lê o arquivo para montar a reserva. Agora ficam as recusas desde o
  início da rodada (`_ROUND_STARTED_AT`); as de rodadas anteriores saem na primeira gravação, e a
  rodada seguinte continua começando sem exclusões.
- Council 1.6.0 alinhado: usa só as recusas da rodada do catálogo atual e não exclui por falhas
  de rodadas anteriores (ver `../council/SKILL.md`).

## Correções V5.2.8 (seletor `5d5835344e395a0e…`, banner `5.2.8`)

O catálogo de cada rodada reflete o que o provedor oferece naquele momento.

- **Sem quarentena entre rodadas.** Falha numa rodada não tira o modelo da próxima (o servidor
  pode só estar sobrecarregado naquele horário) nem desconta pontos dele; a latência medida em
  respostas OK continua pesando. Dentro da rodada nada muda: quem falha no probe é descartado e o
  disjuntor desliga a fonte com falhas reais. Removidos `REL_DEAD_FAILS`/`HERMES_REL_DEAD_FAILS`
  e `REL_FAIL_PENALTY`/`HERMES_REL_FAIL_PENALTY`; `reliability.json` segue registrando falhas.
- **Filtro de "não é LLM de texto" usa as modalidades declaradas.** Quando o catálogo traz
  `architecture.input_modalities`/`output_modalities` (OpenRouter, Nous), entra quem tem texto
  na entrada e só texto na saída, e os termos de bloqueio (embed, guard, rerank…) valem só no
  ID/nome. Antes, o termo `video` na descrição derrubava LLMs que aceitam vídeo como entrada.
  Sem modalidades declaradas (NVIDIA, Cloudflare, Google) o filtro é o de antes.
- Efeito nos catálogos de 02/12: Nous 1 → 2 (`stepfun/step-3.7-flash:free` entra); OpenRouter
  9 → 11 (entram `gemma-4-26b-a4b-it`, `gemma-4-31b-it`, `nemotron-3.5-super-vl`,
  `nemotron-3-nano-omni-30b-a3b-reasoning`; saem `lyria-3-clip-preview` e `lyria-3-pro-preview`,
  geradores de música que passavam pelo filtro antigo).
- LIVE/rodada real da V5.2.8: **pendente** — a primeira é o próximo cron após a instalação.

## Correções V5.2.7 (seletor `0000f91ba3cf786c…`, banner `5.2.7`)

Só a camada de gravação mudou; a seleção é a da V5.2.6.

- **Gravação do config preserva o documento.** `atomic_write_yaml` reaplica sobre o arquivo atual
  (ruamel round-trip, mesma técnica do gravador do Hermes) só o que mudou: comentários, ordem,
  aspas e linhas intocadas ficam. A comparação usa a leitura PyYAML dos dois lados, então
  `mode: off` não vira `false`; strings ambíguas em YAML 1.1 novas saem entre aspas. Se o ruamel
  faltar ou o resultado não reler idêntico ao config pretendido, grava YAML simples. O log diz o
  modo ("preservando formatação e comentários" ou "YAML simples"). Na rodada de produção de 01/12
  23:46 a V5.2.6 mudou 401 linhas do config; o mesmo config gravado pela V5.2.7 muda 37.
- **Backup em `<HERMES_HOME>/backups/config/config.yaml.bak.<ts>` (0600).** O Hermes já movia os
  `config.yaml.bak.*` deixados ao lado do config para lá, e o log apontava um caminho inexistente.
- Cron: o script roda no interpretador do venv de dependências do Hermes, que tem o ruamel.
- Rodada de produção da V5.2.7: cron de 02/12 02:00 (gravou preservando formatação; backup em
  `backups/config/`). Publicada no main (`f724e67`).

## Correções V5.2.6 (seletor `33fc5cd345f5ad4d…`, banner `5.2.6`)

Validadas offline (79 testes + invariantes), numa LIVE **dry-run** em 01/12 23:21 (rc 0, 13
probes, os 7 papéis propostos aprovados no probe) e numa rodada de produção em 01/12 23:46 (cron
do perfil pesquisa: 14 probes, 7 papéis gravados, restart do gateway concluído). Publicada no main
(`c4e5769`).

- **Registro único de probes da rodada** (`_ROUND_PROBES`, chave `(fonte, model_id)`): dentro de
  `run()` cada rota é sondada no máximo uma vez; a 2ª consulta devolve o resultado registrado
  sem rede e sem tocar disjuntor, confiabilidade ou relatório. É também a prova do gate final.
- **S1:** `run()` = `begin_round()` → `_run_round()` → `end_round()` (em `finally`).
  `begin_round` zera todo o estado de rodada, inclusive `_PROBE_PASSED`, `_PROBE_CACHE`,
  `_MOA_REFS_WARNED` e o contador de probes; fora de `run()` o registro é `None`.
- **B2:** `select_moa_references` sonda primeiro as refs novas (ranking, até 6 levas); havendo vaga
  (D1), as refs antigas viram candidatas adicionais. `legacy_ref_candidates` faz a união de
  `moa.reference_models` e `moa.presets.default.reference_models` sem repetir rota; ref fora do
  pool atual é excluída (sem rota para sondar). Cada antiga é sondada uma vez (ou reaproveitada
  do registro): aprovada fica, reprovada sai. `apply_config` grava a MESMA lista aprovada nos dois
  lugares; lista vazia substitui as refs antigas. `--skip-probe` (só dry-run) não sonda.
- **B3:** `warn_empty_moa_references(count)` recebe só o número de refs APROVADAS da lista final.
  0 → `MOA_NO_REFS_WARNING` ("MoA sem modelos de referência aprovados. Agregador operará sem
  referências."); parcial → aviso `N/M` distinto; completo ou `MOA_REFERENCE_COUNT=0` → nada.
  Uma vez por rodada.
- **B4:** família reprovada em qualquer probe da rodada (`_ROUND_REJECTED_FAMILIES`, guardada em
  forma canônica) não volta em nenhum papel: `_alive` (toda re-seleção), `_blocked_reason`
  (fallbacks e refs, antes do probe) e `choose_moa_references` (filtro próprio). A comparação usa
  `canonical_family`, então alias e a mesma família em outro provedor também ficam de fora.
- **B5:** `select_fallbacks` sonda a seleção inicial e, enquanto houver vaga, re-seleciona em levas
  (perfis vagos, diversidade calculada sobre os já aprovados) entre os candidatos vivos ainda não
  tentados, até preencher `FALLBACK_COUNT` ou esgotar. Falha da FONTE (sem credencial, cota da
  conta, fonte desligada, teto) não consome a família, que pode ter outra rota. Exit 3 só com zero
  fallbacks aprovados; menos de 3 aprovados gera aviso e grava só os aprovados.
- **B6:** MOA que coincide com a família do MAIN, família morta ou fonte desligada é re-selecionado
  SEM probe, sem gastar tentativa e sem marcar a família do MAIN como reprovada.
- **B8:** Cloudflare 4006 (cota diária da CONTA) marca `account_quota` e desliga a Cloudflare no
  resto da rodada. 403/400 de um modelo `@cf/*` específico continuam reprovando só aquele modelo.
- **B9:** o preenchimento de fallback legado sem probe foi removido. Legado do config que está no
  pool concorre como qualquer candidato (sem prioridade, D2) e só entra se aprovar no probe.
- **B10:** só resposta HTTP nova conta: replay do registro, replay do cache Google, fonte sem
  credencial e Codex (sem chamada HTTP) não incrementam disjuntor nem confiabilidade. O warm-up
  pós-seleção também não registra confiabilidade para resultado `cached` (D4).
- **Tentativas:** só reprovação do MODELO gasta tentativa do papel (`_counts_as_attempt`); não
  gastam: não-free, sem credencial, cota da conta, fonte desligada, teto de probes.

### Decisões (D1-D6)

| # | Decisão | Onde |
|---|---|---|
| D1 | Refs antigas entram como candidatas depois das novas, também quando já há 1 nova aprovada | `select_moa_references` |
| D2 | Fallback legado sem prioridade de ordem: ranking normal | `select_fallbacks` |
| D3 | Teto de chamadas HTTP de probe por rodada: `HERMES_PROBE_BUDGET` (padrão 40). Atingido = "esgotado": não sonda mais, aborta só se faltar papel obrigatório, nunca grava não sondado | `probe_ok` |
| D4 | Warm-up do Google reaproveita o cache do probe sem registrar confiabilidade de novo | `run_warmups` |
| D5 | `HERMES_MOA_REFERENCE_COUNT=0` = "não mexe": refs não são sondadas nem reescritas e ficam fora do gate final. **Risco:** nesse modo refs antigas não testadas permanecem no config | `apply_config`, `final_probe_gate` |
| D6 | Fonte sem credencial: desligada na rodada, sem contar no disjuntor e sem reprovar a família | `probe_ok` |

## Disjuntor por fonte (V5.2.5)

- Após `HERMES_SOURCE_FAIL_LIMIT` (padrão 2) falhas REAIS no probe na mesma rodada (503, timeout,
  cota 429, corpo inválido), a fonte sai da re-seleção de MAIN/MOA/fallbacks/refs e o seletor segue
  com os outros provedores. Fontes com disjuntor: `HERMES_BREAKER_SOURCES` (padrão `google`).
- Reprovação por "não é free" (Google `limit 0`, Cloudflare 5035) não conta para o disjuntor nem
  gasta tentativa do papel (log: "descartado sem gastar tentativa"). Até a V5.2.9 o 5035 só
  chamava `mark_not_free()` sem gravar `not_free=True` no resultado e gastava tentativa (log:
  "NÃO-FREE …" seguido de "reprovado no probe (tentativa N/8)") — corrigido na V5.2.10.
  Todo ramo que reconhece "pago" precisa gravar `not_free=True` no `result`: é o `_LAST_PROBE`
  que `_counts_as_attempt()` e `_route_level_failure()` leem, não o `not_free.json`.
- MOA não pode ser uma família já reprovada como MAIN na rodada.
- V5.2.6: independentemente de `HERMES_BREAKER_SOURCES`, falta de credencial (D6) e Cloudflare
  4006 (B8) desligam a fonte na hora; só resposta HTTP nova incrementa o contador (B10).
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
- Para responder "quais modelos estão ativos", leia o `config.yaml` do perfil (`model.default`, `auxiliary.moa_aggregator`, `moa.presets.default.reference_models`, `fallback_providers`) e o bloco "SELEÇÃO FINAL" do `model-selector/last_run_v5.log`; não use memória da conversa nem seleções antigas sem verificação. `model-selector/state.json` só muda em rodada que gravou — numa rodada abortada (exit 3) ele e o config ficam com a última seleção gravada, que pode ser de outro dia; diga a data (`updated_at`).
- **"Rodou?" ≠ "selecionou"**: responda com a primeira e a última linha de `last_run_v5.log` (banner+hora e RESULTADO/ABORTADA) e o `Last run`/`Dispatch` de `hermes -p <perfil> cron list` (mostra exit code e catch-up de disparo perdido). Uma rodada por dia em vez de três = máquina/gateway desligado nos horários, não defeito do seletor.

## Important

- `not_free` é momentâneo na V5 (`HERMES_NOT_FREE_TTL_S`, padrão 0).
- Nenhuma credencial é gravada na skill.
