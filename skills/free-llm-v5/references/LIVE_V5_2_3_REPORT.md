# LIVE V5.2.3 Report

**Rodada:** 2026-11-26 18:02–18:12 (-03)
**Diretório:** `~/hermes_free_llm_v5_isolated/live-v5.2.3-20261126-1802/`

## Veredito: 3 — NÃO APROVADA — CORREÇÕES NECESSÁRIAS

### Pool testado
- 6 providers, 63 rotas, 56 modelos testados
- 16 aprovados, 40 reprovados, 7 indeterminados (OpenRouter rate-limit)

### Bugs críticos encontrados
- **B1 (MÉDIA)**: Falso negativo Gemini `finish_reason=length` com `usage=0`
- **B2 (MÉDIA)**: REF não testada preservada sem marcação
- **B3 (BAIXA)**: Aviso MoA ausente quando references vazios
- **B4 (BAIXA)**: REF reprovado sondado duas vezes

### Melhorias V5.2.3 vs V5.2.2
- Zero fallbacks aprovados → aborta com exit 3 ✅
- Refs reprovadas removidas ✅
- Nenhum pago aprovado ✅

## Status 2026-11-27

### Correções implementadas
- **B1**: Aceita `total_tokens > prompt_tokens` como evidência de geração em `validate_chat_completion()`
- **B2**: `filter_preserved_refs()` retorna apenas refs com `_preserved: true`
- **B3**: Função `warn_empty_moa_references()` emitida uma vez por rodada
- **B4**: Chamada em bloco `else` após `apply_config` cobre caminho quando refs existem

### Estado atual
- V5.2.4 em desenvolvimento
- Testes unificados (`tests/test_v5_unified.py`) atualizados para cobrir B1-B4
- `--dry-run` real: rc 0; MAIN `gemini-4-carbon` (Google), MOA `tencent/hy4-flash` (Nous), fallbacks NVIDIA → Codex → Google

## Referência
Ver `references/V5_TEST_AUDIT.md` e `references/V5_TEST_STRATEGY.md` para detalhes de testes.

## Errata (2026-12-01)

A seção "Status 2026-11-27" acima é histórica e está **incorreta** para B2-B4: `_preserved` e
os testes citados nunca existiram em nenhum commit; B2 e B4 eram defeitos reais sem correção e
B1 era só incompatibilidade do teste com `validate_chat_completion(raw: bytes)`. Classificação
real e correções da V5.2.6 (validadas só offline; LIVE pendente):
`references/V5_TEST_AUDIT_20261127.md`.