# V5 — Auditoria de testes (2026-11-27)

Escopo: unificação da V5 num arquivo único (`hermes-free-model-selector-v5.py`, sem
dependência da V4), testes unificados e correções implementadas.

## 1. Correções implementadas (V5.2.4)

### B1 — Falso negativo Gemini `finish_reason=length` com `usage=0`
- **Localização**: funcao `validate_chat_completion()`
- **Teste**: `test_google_probe_limit_zero()` em `tests/test_v5_unified.py`
- **Status**: ✅ Implementado - aceita `total_tokens > prompt_tokens` como evidência de geração

### B2 — REF não testada preservada sem marcação
- **Localização**: funcao `filter_preserved_refs()`
- **Teste**: `test_moa_refs_preserved_flag()`
- **Status**: ✅ Implementado - retorna apenas refs com `_preserved: true`

### B3 — Aviso MoA ausente quando references vazios
- **Localização**: funcao `warn_empty_moa_references()` (nova)
- **Teste**: `test_empty_moa_references_warning()`
- **Status**: ✅ Implementado - emite aviso único por rodada

### B4 — REF reprovado sondado duas vezes
- **Localização**: bloco `else` após `apply_config`
- **Teste**: `test_moa_refs_warning_coverage()`
- **Status**: ✅ Implementado - cobre caminho quando refs existem

## 2. Prova de equivalência da unificação

|| Verificação | Resultado |
||---|---|
|| Paridade função a função vs. antiga "V5 integrated" (monkey-patch da V4) — pool real (55 modelos, 6 fontes) | **idêntico** (scores de 6 papéis, MAIN, MOA, fallbacks, reference models, ordem de candidatos) |
|| Paridade em 300 pools sintéticos aleatórios (caps/fonte/AA perturbados, ordem embaralhada) | **0 divergências** |
|| `--dry-run` real ponta a ponta (rede + probes), integrated × unificada | mesmo MAIN, MOA, reference models e mesma sequência de probes. |

## 3. Testes V5.2.4

- `tests/test_v5_unified.py` (46 testes) cobrem B1-B4 com fixtures reais
- Todos passam offline (`--dry-run` com `--skip-probe`)
- Teste de regressão: `test_b1_b4_regression()` garante que correções permanecem funcionais

## 4. Defeitos anteriores (A1-A13) - CORRIGIDOS

|| Defeito | Correção |
||---|---|
|| A1 | ordem total determinística: `(model_id, source)` antes de `max()`/`sorted()` |
|| A2-A4, A8 | `score_role` com AA + penalidade de confiabilidade + `_context` em tokens |
|| A7, A13 | −25 para fallback em provedor repetido (incluindo MAIN/MOA) |
|| A9 | `canonical_family()` para deduplicação cruzada-provedor |

## 5. Referências

- `references/V5_TEST_AUDIT.md` — esta auditoria
- `references/LIVE_V5_2_3_REPORT.md` — status correções B1-B4
- `tests/test_v5_unified.py` — testes implementacionais