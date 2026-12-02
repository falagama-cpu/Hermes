# Validação contínua OFFLINE do seletor (validation_runner)

`scripts/validation_runner.py` (no clone/branch a partir da V5.2.6) é o orquestrador permanente de
auditoria offline. Use-o em vez de montar comandos soltos a cada rodada.

## Rodar

```bash
cd <clone>   # ex.: ~/hermes_free_llm_v5_isolated/Hermes-v526
export TMPDIR=<fora de ~/.hermes>      # o TMPDIR do Hermes aponta para ~/.hermes/.../scratch
env -u HERMES_HOME PYTHONDONTWRITEBYTECODE=1 ~/.hermes/hermes-agent/venv/bin/python -B \
  skills/free-llm-v5/scripts/validation_runner.py --state-dir <dir fora de ~/.hermes> \
  [--base <sha>] [--branch <branch>] [--only ID ...] [--force] [--import-findings JSON] [--list]
```

Saídas no `--state-dir`: `runs/<id>/<check>.log` + `progress.json`, `manifest.json` (última execução
concluída), `state.json` (histórico + falhas), `FINAL_REPORT.md` (único, regenerado). Exit 1 com FAIL/BLOCKED.
Estado final: `PASS`, `FAIL`, `BLOCKED` (check offline bloqueado), `OFFLINE_VALIDATED_LIVE_PENDING`
(tudo offline ok, falta LIVE), `VALIDATED_PENDING_AUTHORIZATION` (só instalação/push aguardam) ou
`VALIDATED_DEPLOYED` (LIVE, instalação e push feitos fora do runner e conferidos; nunca vira PASS).
O runner nunca executa LIVE/instalação/push. `--live-evidence <RUN_DIR>` confere (só leitura) uma LIVE
feita fora dele com autorização (`hashes_inicio.txt` com o sha do seletor atual + `results/summary.json`:
rc 0, `propostos_sem_aprovacao` vazio, 0 rotas 2x, teto, 0 segredos, HOME removido, produção igual);
aprovada, a etapa LIVE vira SKIPPED com justificativa — nunca PASS — e docs.coherence passa a exigir
que o relatório cite o diretório da LIVE em vez de "pendente". Evidência de outro seletor = BLOCKED
(falta LIVE desta versão). `install.evidence` (todas as cópias instaladas do seletor = sha atual,
leitura) e `publish.evidence` (HEAD em `origin/<branch>` ou `origin/main`, refs locais: rode
`git fetch` antes) fazem o mesmo para instalação e push.

## Verificações

env.git (branch, HEAD descende da base), env.paths (caminho CONCRETO de produção no código;
placeholder `<perfil>` não conta), env.version, sel.compile, sel.ruff (SKIPPED se não instalado —
`uvx` baixaria da rede), tests.markers (só o expectedFailure A1, nenhum skip), tests.fixture_secrets,
tests.unified (contagem esperada + A1), tests.invariants (`tests/test_round_invariants.py`, 200
sementes), tests.mutants, tools.tests (`tests/test_audit_tools.py`), tools.critico
(`scripts/critico_fallbacks.py`), tests.compare_v525 (cópia isolada via `git archive`: regressões têm
de falhar na versão anterior; B1 tem de passar), docs.coherence (sha atual do seletor em SKILL.md,
relatório e `audit_copies.KNOWN`; contagens; LIVE marcada pendente), docs.diff_check, prod.untouched
(snapshot só-leitura de toda cópia do seletor e `config.yaml` sob `~/.hermes` + git do `~/Hermes`,
início × fim).

Ao publicar uma versão nova do seletor: atualize `CHECK_PARAMS` (versão esperada, contagem de
testes, commit/sha/F-E da versão anterior) e `audit_copies.KNOWN`; senão docs.coherence/compare falham.

## Regras de desenho (valem para qualquer auditor novo)

- **Reuso só com prova:** fingerprint = entradas + parâmetros + deps + sha do próprio runner; a
  evidência salva precisa bater no sha256. FAIL nunca é reutilizado. Mudar o runner invalida tudo
  (rodada completa ~3 min); sem mudanças a rodada leva < 1 s.
- **Falhas com ID estável** (ferramenta|teste|arquivo|causa): abre, reabre se voltar, FIXED quando o
  check ligado passa, blocked após 5 ciclos. Falha corrigida antes do runner existir entra via
  `--import-findings` (com `check` ligado, `regression`, `evidence`); `--import-findings` também anota
  `resolution` em falha detectada pelo próprio runner (ex.: falso positivo da verificação).
- **Sandbox de subprocesso:** env sem credenciais/`*_BASE_URL`, HOME e TMPDIR descartáveis,
  `sitecustomize` no PYTHONPATH bloqueando socket/DNS e registrando cada tentativa. Não confie em
  `--dry-run` como garantia de offline.
- **O runner não edita código:** aponta, confirma a correção e registra. Quem corrige é o agente.

## Mutantes

O check reintroduz defeitos conhecidos numa cópia (sem replay do registro de probes; `apply_config`
antigo + gate desligado; sem teto de probes; `_alive` sem filtro) e exige que ALGUMA suíte os pegue.
Um mutante que sobrevive só aos invariantes pode ser defesa em camadas (ex.: `_blocked_reason` antes
do probe mantém o invariante mesmo com `_alive` quebrado) — avalie contra todas as suítes antes de
chamar de buraco de teste. Mutação cujo trecho não casa exatamente 1 vez = FAIL "desatualizada".

## Medir o rc de uma versão antiga num cenário

Um teste de regressão que falha na versão antiga não diz o rc dela. Subclasse o harness
(`T12V526Interactions`) com `assert_invariants` no-op, chame `run_live(oracle, config)` e leia rc,
nº de probes, rotas repetidas e fallbacks gravados. Rode com a pasta `tests/` atual copiada ao lado
do seletor antigo. Só escreva "a versão X saía com N" depois disso.
