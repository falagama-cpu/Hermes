# Rodada LIVE / auditoria do seletor — procedimento

Passo a passo para auditar uma versão do seletor com chamadas reais sem tocar produção.
Cada passo tem o comando que funciona e o pitfall que custa tempo.

## 1. Identificar o alvo (antes de qualquer comando git)

- Repositório canônico da skill: `~/Hermes` (`github.com/falagama-cpu/Hermes`), caminho
  `skills/free-llm-v5/`. NÃO é `~/.hermes/hermes-agent` (checkout do runtime Hermes).
  Antes de qualquer git, confirme onde o commit existe:
  `for g in $(find ~ -maxdepth 4 -name .git -type d); do git -C ${g%/.git} cat-file -e <sha>^{commit} 2>/dev/null && echo ${g%/.git}; done`
- Confirme o remoto sem escrever no repo: `git ls-remote <url> refs/heads/main`.
- Extraia o alvo sem checkout: `git -C ~/Hermes archive <sha> skills/free-llm-v5 | tar -x -C $RUN/src`.
- Identifique versões por **sha256**, nunca pelo banner: várias cópias diferentes declaram o
  mesmo `SELECTOR_VERSION`. Compare sempre: produção (`~/.hermes/scripts/` e
  `~/.hermes/profiles/pesquisa/scripts/`), GitHub main, cópias congeladas em
  `~/hermes_free_llm_v5_isolated/v5.2.2-dev/v52x-frozen/`. `diff | grep -c '^[<>]'` dá o tamanho do delta.
- "Vigente" para o Fabio = a versão no GitHub main (não a cópia de produção).

## 2. Linha de base

Em `$RUN/baseline/`: sha256 de `config.yaml`, `.env`, `auth.json`, `model-selector/*`, `scripts/*`,
`cron/*` (default + pesquisa), PID do gateway (`pgrep -f 'gateway run'`), `git status --porcelain` + HEAD
do `~/Hermes`. Repita no fim e compare com `diff`.

## 3. Execução LIVE

Harness atual (V5.2.6+): `~/hermes_free_llm_v5_isolated/live-v5.2.6-*/live_v526.py <RUN> <scripts_alvo>
<scripts_versao_anterior>` — só a seleção (censo desligado; `LIVE_CENSUS=1` liga), ~1 min e ~23
chamadas; acrescenta invariantes da rodada e foto da produção antes/depois. Grave antes
`hashes_inicio.txt` (sha256 do harness e dos dois seletores) — o `validation_runner --live-evidence`
confere por ele que o seletor sondado é o atual.

Harness antigo: `~/hermes_free_llm_v5_isolated/v5.2.2-dev/harness/live_v523.py <RUN> <scripts_alvo> <scripts_v522>`
(roda com `~/.hermes/hermes-agent/venv/bin/python`, que tem PyYAML; dura ~6 min — rode em background
com notify). Ele já faz: HOME descartável, `--dry-run --force --cron-mode`, `HERMES_GATEWAY_RESTART=0`,
`HERMES_CODEX_REFRESH=0`, subprocess bloqueado, gravador de chamadas com shape sanitizado, fixtures,
validação v523×v522 por corpo, censo de 1 ping por candidato com corte em 402/401/2×429.
Saídas: `results/{summary.json,calls.jsonl,warmups.jsonl,selection_stdout.txt,pool.json,fixtures/}`.

- `segredos_em_resultados > 0`: localize por NOME de variável, nunca imprima o valor; normalmente
  são valores não-secretos do `.env` (account id, allowlist de telefones, caminho) dentro de
  `results/state_in/config.yaml` — mascare como `<REDACTED:NOME>` nessa cópia.
- **Harness que bloqueia `subprocess.run` precisa restaurar o original antes da foto final da
  produção** (ela usa `git`); senão cai DEPOIS da seleção, sem `summary.json` e sem apagar o HOME
  descartável nem a cópia do `auth.json`.
- **Se o harness cair depois da seleção, NÃO rode de novo** (gasta cota): zere e apague à mão
  `home/auth.json` (`head -c $(stat -c %s f) /dev/zero > f; rm f`), confira `home/` contra
  `results/state_in/` e apague-o, e refaça o resumo só a partir de `calls/warmups/pool/stdout`
  gravados (script `postprocess.py` ao lado do harness).
- Divergência de validador entre versões só existe nas respostas HTTP 200: erros HTTP não chegam ao
  `validate_chat_completion` — relate "0 divergências em N respostas 200", não em todas as chamadas.
- Leia `selection_stdout.txt` inteiro: MAIN aprovado não gera linha própria; a sequência real
  sai das linhas "reprovado (tentativa n/8)" + "Warm-up probe ... OK".
- Compare com `~/.hermes/profiles/pesquisa/model-selector/last_run_v5.log` e `selector.log` do
  último cron: dá evidência de produção para defeitos que o dry-run não alcança (ex.: refs).

## 4. Teste crítico offline (sem --dry-run)

Cenário: MAIN e MOA aprovados, todos os fallbacks reprovados → esperado exit 3, `config.yaml`
byte a byte, sem restart. Script: carregar o seletor por `importlib` com `HERMES_HOME` num HOME
descartável (copiar `config.yaml` + caches `aa_cache/benchlm_cache/reliability/state/not_free/nvidia_*`),
bloquear `urllib.request.urlopen`, `subprocess.*` e `os.kill`, substituir:
- `collect_models` → pool real da rodada (`results/pool.json`); o fixture antigo do repo não tem
  `_provider` e quebra com `ERRO FATAL: '_provider'`.
- `probe_ok` → aprova as 2 primeiras sondas, reprova o resto; adicionar a `_ROUND_REJECTED_FAMILIES`
  só com `hasattr` (não existe na V5.2.2).
Rode `main()` com `--force --cron-mode`, snapshot sha256 do HOME antes/depois. Rode o mesmo
script contra a versão anterior para a coluna de comparação.

Versão mantida (a partir da V5.2.6): `scripts/critico_fallbacks.py [--scripts DIR] [--fixture JSON]`
— fixture `tests/fixtures/live_20261201.json`, HOME `mkdtemp` próprio, socket/DNS/subprocess/os.kill
bloqueados, falsifica só `warmup_model`, veredito PASS/FAIL (exit 3 + estado intacto + sem efeitos
colaterais + nenhuma rota 2x). NÃO use o script antigo da pasta da LIVE de 01/12: lia o perfil de
produção, fazia `rmtree` no caminho de argv, trocava `probe_ok` inteiro (não exercita a 5.2.6) e, sem o
cache AA do perfil, sai 4 sem chegar aos fallbacks.
Abort regrava `catalog.{json,yaml}` (por desenho: `write_catalog` roda ANTES da seleção) e
`selector.log`; o contrato "estado intacto" vale para config, backups, `state.json`, `history.jsonl`,
`reliability.json` — exclua só esses dois artefatos e logs da comparação.

**Replay determinístico com oráculo (para provar correção de seleção sem gastar cota):** mesmo
esqueleto, mas o oráculo responde pelo veredito REAL do modelo na rodada LIVE (`results/warmups.jsonl`,
chave `(source, model)` → campos `ok/http_status/reason/quota_exhausted/not_free`; ausente = reprovado).
O replay tem de reproduzir o rc e a sequência de probes da rodada real na versão antiga (prova de que
reproduz o bug) antes de valer como aceitação da versão nova.
- Mocke `warmup_model` (não `probe_ok`): assim `probe_ok`, `_ROUND_REJECTED_FAMILIES`, `_LAST_PROBE`
  e o disjuntor rodam o código real.
- Com pool CRU (`results/pool.json`), não mocke `aa_scores.annotate`/`benchlm_scores.annotate`/
  `load_reliability`: copie os caches para o HOME descartável, senão nenhum modelo recebe `_aa` → rc 4
  (`audit_gate`). Com o fixture já anotado (`live_20261201.json`: modelos pós-quarentena com `_aa` +
  `aa_status`/`benchlm_status`), mocke `annotate` devolvendo esse status e `load_reliability` → `{}`
  — reproduz a rodada sem ler produção.
- Registre a fase de cada probe (lendo `selector.log` do HOME descartável) e detecte família sondada
  2× na rodada — é a assinatura do B4. Em dry-run o `selector.log` não é gravado.
- Cenários prontos (b5 oráculo LIVE, b4 sonda dupla, b2 refs gravadas sem probe, b9 legado × free_gate):
  `~/.hermes/profiles/pesquisa/cache/scratch/audit525/cenarios.py <scripts_dir> <cenario>`.
Para cenários de provider (ex.: cota da conta Cloudflare), injete o veredito por fonte e conte
probes por provider.

## 5. Testes do commit

`cd src/skills/free-llm-v5 && HERMES_HOME=$RUN/tmp_home python -m unittest tests.test_v5_unified`.
Para cada teste vermelho, decida pelo CÓDIGO se é defeito real ou teste com API errada
(TypeError de assinatura = teste desalinhado; assert de comportamento = conferir no código e
em log de produção antes de classificar).

## 6. Preservação e atribuição

Diferenças de hash em produção não são automaticamente culpa da rodada: confira `stat` (mtime)
e logs. Causas normais: `auth.json` reescrito por rotação de credencial da própria sessão do
agente (`agent.log`: `Credential 401 … rotated`) ou de outro processo Hermes; `cron/jobs.json`,
`executions.db`, `ticker_*` por jobs periódicos (ex.: `byox-watchdog`). Prove que o seletor não
tem caminho de escrita (só lê `$HERMES_HOME/auth.json`; refresh desligado; 0 subprocessos).

## 6b. Auditoria READ-ONLY de um clone/branch candidato

- Linha de base: `find . -path ./.git -prune -o -type f -print0 | sort -z | xargs -0 sha256sum` antes e
  depois; HEAD; `git --no-optional-locks status --porcelain --ignored` (o `git status` comum reescreve
  `.git/index`).
- Importe/teste com `PYTHONDONTWRITEBYTECODE=1 python -B` e `sys.dont_write_bytecode=True` — senão
  aparece `__pycache__` dentro do clone auditado.
- Antes de analisar seleção, confirme a função ATIVA em runtime: o bloco `SELECTION_MODE` no fim do
  arquivo rebinda `family_candidates/best_route_for_family/group_by_family/fallback_score` para `_v52_*`,
  mas mantém o `choose_fallbacks` da infraestrutura; `_v51_*` só vale com `HERMES_V5_SELECTION=5.1`.
- Rode a suíte do commit antes de ler os testes que criam subprocessos só depois de confirmar que usam
  HOME temporário (`T6Wrapper` usa `_clean_env`), e confira hashes de produção ao fim.

## 7. Relatório

`$RUN/LIVE_V5.2.3_RELATORIO.md` com as seções A–K + veredito (1–4) do procedimento do Fabio;
tabela de probes gerada por script a partir de `warmups.jsonl` + `calls.jsonl`. Cada bug: ID,
severidade, reprodução, evidência, impacto, função, recomendação. Não corrigir nem instalar na rodada.
