#!/usr/bin/env python3
"""Invariantes de rodada do seletor V5.2.6 sob resultados de probe aleatórios (offline).

Cada caso é uma rodada COMPLETA (main(), sem --dry-run na maioria) sobre o pool real de
01/12/2026 (fixtures/live_20261201.json), com um oráculo de probe sorteado por semente:
aprovado, 503, cota 429 do Google, "não é free", Cloudflare 4006 (cota da conta) e fonte
sem credencial; config de partida com refs/fallbacks antigos sorteados; teto de probes,
FALLBACK_COUNT e MOA_REFERENCE_COUNT sorteados. Sementes fixas: falha reproduzível com
`SEED=<n> python3 tests/test_round_invariants.py`.

Contratos verificados em toda rodada:
  - código de saída 0, 3 ou 4; nenhuma rota sondada duas vezes; nunca mais probes HTTP que o teto;
  - abort/bloqueio: config.yaml, state.json, history.jsonl e reliability.json byte a byte iguais;
  - gravação: toda entrada escrita pelo seletor foi APROVADA no probe desta rodada (refs fora
    só com MOA_REFERENCE_COUNT=0, que preserva as refs como estavam — D5);
  - nenhuma família reprovada por defeito do modelo nesta rodada é gravada;
  - nenhuma família ocupa dois papéis (MAIN, MOA, fallbacks, refs).
"""
from __future__ import annotations

import os
import random
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_v5_unified as U  # noqa: E402  (módulo irmão; import qualificado: não recoleta seus testes)

SEEDS = [int(os.environ["SEED"])] if os.environ.get("SEED") else list(range(200))
OK = {"ok": True, "http_status": 200, "latency_ms": 100}
DOWN = {"ok": False, "http_status": 503, "reason": "HTTP 503"}
QUOTA = {"ok": False, "http_status": 429, "quota_exhausted": True, "reason": "google: cota diária esgotada (429)"}
NOT_FREE = {"ok": False, "http_status": 429, "not_free": True, "reason": "não é free (limit: 0)"}
CF4006 = {"ok": False, "http_status": 429, "quota_exhausted": True, "account_quota": True,
          "reason": "cloudflare: cota diária de neurons esgotada (code 4006)"}
NO_CRED = {"ok": False, "reason": "sem credencial", "no_credential": True}
SOURCE_FAULT = ("no_credential", "account_quota")


class RoundInvariants(U.Base):
    # Harness de rodada completa reaproveitado de T12V526Interactions (mesma montagem).
    VERDICT = U.T12V526Interactions.VERDICT
    setUp = U.T12V526Interactions.setUp
    models = U.T12V526Interactions.models
    entry = U.T12V526Interactions.entry
    run_live = U.T12V526Interactions.run_live
    refs = staticmethod(U.T12V526Interactions.refs)

    def assert_invariants(self, calls, written):  # chamado por run_live; contratos acima
        self._calls, self._written = calls, written

    def scenario(self, seed):
        rnd = random.Random(seed)
        models = self.models()
        sources = sorted({m["_source"] for m in models})
        no_cred = {s for s in sources if rnd.random() < 0.12}
        verdict = {}
        for m in models:
            src = m["_source"]
            if src in no_cred:
                r = NO_CRED
            else:
                pool = [OK] * 4 + [DOWN] * 4
                if src == "google":
                    pool += [QUOTA, NOT_FREE, NOT_FREE]
                if src == "cloudflare":
                    pool += [CF4006, CF4006]
                r = rnd.choice(pool)
            verdict[(src, m["_model_id"])] = r
        pick = lambda k: [self.entry(m["_model_id"]) for m in rnd.sample(models, k)]
        cfg = {"model": {"default": "antes", "provider": "p"}}
        if rnd.random() < 0.7:
            cfg["fallback_providers"] = pick(rnd.randint(1, 3))
        if rnd.random() < 0.8:
            cfg["moa"] = {"reference_models": pick(rnd.randint(0, 2)),
                          "presets": {"default": {"reference_models": pick(rnd.randint(0, 2))}}}
        knobs = {"budget": rnd.choice([4, 8, 15, 40]), "fallbacks": rnd.choice([1, 2, 3]),
                 "refs": rnd.choice([0, 1, 2]), "dry_run": rnd.random() < 0.15}
        return verdict, cfg, knobs

    def check(self, seed):
        s = self.sel
        verdict, cfg, k = self.scenario(seed)
        fam = {(m["_source"], m["_model_id"]): s.canonical_family(m["_family"]) for m in self.models()}
        oracle = lambda m, calls: dict(verdict[(m["_source"], m["_model_id"])])
        with mock.patch.object(s, "MOA_REFERENCE_COUNT", k["refs"]), \
             mock.patch.object(s, "FALLBACK_COUNT", k["fallbacks"]):
            rc, calls, _, before, after, logs = self.run_live(oracle, cfg, dry_run=k["dry_run"],
                                                              budget=k["budget"])
        ctx = f"seed={seed} knobs={k} rc={rc}"
        routes = [(src, mid) for src, mid, _ in calls]
        self.assertIn(rc, (0, 3, 4), ctx)
        self.assertEqual(len(routes), len(set(routes)), f"{ctx}: rota sondada 2x")
        real = [r for r in routes if not verdict[r].get("no_credential")]
        self.assertLessEqual(len(real), k["budget"], f"{ctx}: passou do teto de probes")
        if rc != 0 or k["dry_run"]:
            self.assertEqual(before, after, f"{ctx}: estado alterado sem gravação")
            return rc
        written = self._written
        approved = {r for r, ok in zip(routes, [c[2] for c in calls]) if ok}
        approved_ids = {mid for _, mid in approved}
        rejected = {fam[r] for r in routes if not verdict[r]["ok"]
                    and not any(verdict[r].get(f) for f in SOURCE_FAULT)}
        entries = s._selector_entries(written, include_refs=k["refs"] > 0)
        for role, e in entries:
            if e.get("model") == "antes":
                continue
            self.assertIn(e["model"], approved_ids, f"{ctx}: {role} gravado sem aprovação")
            m = s.find_current(self.models(), e.get("model"), e.get("provider"))
            self.assertIsNotNone(m, f"{ctx}: {role} fora do pool")
            self.assertNotIn(s.canonical_family(m["_family"]), rejected,
                             f"{ctx}: {role} de família reprovada gravado")
        # Exclusividade: uma família por papel primário (MAIN, MOA, REFi, FBi). Preset/auxiliary
        # são cópias do aggregator/refs e já entram na checagem de aprovação acima.
        prim = [(r, s.find_current(self.models(), e.get("model"), e.get("provider")))
                for r, e in s.config_roles(written)
                if (k["refs"] > 0 or not r.startswith("REF")) and e.get("model") != "antes"]
        fams = [s.canonical_family(m["_family"]) for _, m in prim]
        self.assertEqual(len(fams), len(set(fams)), f"{ctx}: família em dois papéis {prim}")
        if k["refs"] == 0:
            self.assertEqual(self.refs(written), self.refs(cfg) if "moa" in cfg else ([], []),
                             f"{ctx}: MOA_REFERENCE_COUNT=0 alterou as refs")
        return rc

    def test_random_rounds_keep_round_invariants(self):
        outcomes = {}
        for seed in SEEDS:
            with self.subTest(seed=seed):
                rc = self.check(seed)
                outcomes[rc] = outcomes.get(rc, 0) + 1
        if len(SEEDS) > 1:  # o sorteio precisa exercitar gravação E abort, senão não prova nada
            self.assertGreater(outcomes.get(0, 0), 0, outcomes)
            self.assertGreater(outcomes.get(3, 0), 0, outcomes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
