#!/usr/bin/env python3
"""Testes offline da V5 unificada (sem rede, sem tocar perfil real).

    python3 tests/test_v5_unified.py          # ou: python3 -m unittest discover tests

Cobre: independência da V4, modos de seleção (5.2 padrão / 5.1 rollback), golden das
duas (5.1 = paridade com a antiga "V5 integrated"), correções A1-A13 da auditoria,
leitura/renovação do token ChatGPT/Codex e o wrapper de cron.
"""
from __future__ import annotations

import base64
import contextlib
import copy
import importlib.util
import io
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
SELECTOR = SCRIPTS / "hermes-free-model-selector-v5.py"
WRAPPER = SCRIPTS / "run_model_selector_v5.py"
FIXTURE = json.loads((HERE / "fixtures" / "pool_20261126.json").read_text(encoding="utf-8"))
logging.disable(logging.CRITICAL)


def _clean_env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not (k.endswith("_BASE_URL") or k.startswith(("HERMES_", "CODEX_", "NOUS_", "OPENROUTER_")))}
    env.update(HERMES_HOME=str(home), CODEX_HOME=str(home / "no-codex-cli"))
    return env


def load_selector(home: Path, src_dir: Path = SCRIPTS, name: str = "sel_v5_test", mode: str = ""):
    """Importa o seletor com HERMES_HOME isolado (lido no import). mode: '' (padrão 5.2) ou '5.1'."""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(_clean_env(home))
    if mode:
        os.environ["HERMES_V5_SELECTION"] = mode
    try:
        sys.path.insert(0, str(src_dir))
        spec = importlib.util.spec_from_file_location(name, src_dir / SELECTOR.name)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(src_dir))
        os.environ.clear()
        os.environ.update(saved)
    return mod


def jwt(exp_in: float, plan: str = "free", account: str = "acc-123") -> str:
    def b64(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    claims = {"exp": int(time.time() + exp_in),
              "https://api.openai.com/auth": {"chatgpt_plan_type": plan, "chatgpt_account_id": account}}
    return f"{b64({'alg': 'none'})}.{b64(claims)}.sig"


class Base(unittest.TestCase):
    MODE = ""

    @classmethod
    def setUpClass(cls):
        cls.home = Path(tempfile.mkdtemp(prefix="t_v5_unified_"))
        (cls.home / "model-selector").mkdir()
        cls.sel = load_selector(cls.home, name=f"sel_v5_test_{cls.__name__}", mode=cls.MODE)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.home, ignore_errors=True)

    def pool(self, rel=None):
        self.sel._REL = rel or {}
        self.sel._AA_STATUS = dict(FIXTURE["aa_status"])
        return copy.deepcopy(FIXTURE["models"])

    def select(self, models):
        s = self.sel
        main = s.choose_main(models)
        fam, src = {main["_family"]}, {main["_source"]}
        moa = s.choose_moa(models, fam, src)
        fam.add(moa["_family"]); src.add(moa["_source"])
        fbs = s.choose_fallbacks(models, fam, src)
        refs = s.choose_moa_references(models, fam | {f["_family"] for f in fbs}, src, 2,
                                       {s._vendor(main), s._vendor(moa)})
        return main, moa, fbs, refs

    def ids(self, sel):
        main, moa, fbs, refs = sel
        return [(x["_model_id"], x["_source"]) for x in [main, moa] + fbs + refs]

    def shuffled(self, seed):
        import random
        p = self.pool()
        random.Random(seed).shuffle(p)
        return p


class Legacy(Base):
    MODE = "5.1"


class T1Standalone(Base):
    def test_imports_without_v4_file(self):
        """Arquivo único: carrega numa pasta que NÃO tem o seletor V4."""
        d = Path(tempfile.mkdtemp(prefix="t_v5_alone_"))
        try:
            for f in ("hermes-free-model-selector-v5.py", "aa_scores.py", "benchlm_scores.py",
                      "nvidia_official_free.py"):
                shutil.copy(SCRIPTS / f, d / f)
            self.assertFalse(list(d.glob("*v4*")))
            mod = load_selector(self.home, src_dir=d, name="sel_v5_alone")
            self.assertTrue(callable(mod.main))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_no_v4_reference_in_code(self):
        code = SELECTOR.read_text(encoding="utf-8")
        self.assertNotIn("hermes-free-model-selector-v4", code)
        self.assertNotIn("spec_from_file_location", code)


class T2Modes(Base):
    def test_default_is_v52(self):
        s = self.sel
        self.assertEqual(s.SELECTION_MODE, "5.2")
        self.assertIs(s.score_role, s._v4_score_role)          # AA + confiabilidade (A2/A3)
        self.assertIs(s.family_candidates, s._v52_family_candidates)
        self.assertIs(s.best_route_for_family, s._v52_best_route_for_family)
        self.assertIs(s.fallback_score, s._v52_fallback_score)
        self.assertEqual(s.SOURCE_BONUS, s._V51_SOURCE_BONUS)

    def test_not_free_is_momentary(self):
        self.assertEqual(self.sel.NOT_FREE_TTL_S, 0)

    def test_canonical_family(self):
        c = self.sel.canonical_family
        self.assertEqual(c("nvidia/nemotron-3-ultra-550b-a55b-20260604"), c("nvidia/nemotron-3-ultra-550b-a55b"))
        # V5.2.10: sufixo MoE "-550b-a55b" sai da chave (NVIDIA × OpenRouter = mesma LLM)
        self.assertEqual(c("nvidia/nemotron-3-ultra-550b-a55b:free"), "nvidia/nemotron-3-ultra")
        self.assertEqual(c("@cf/openai/gpt-oss-120b"), "openai/gpt-oss-120b")
        self.assertNotEqual(c("openai/gpt-oss-120b"), c("openai/gpt-oss-20b"))
        self.assertNotEqual(c("poolside/laguna-s-2.1"), c("poolside/laguna-xs-2.1"))
        self.assertEqual(self.sel.family_key({"id": "x/model-a:free", "canonical_slug": "x/model-a-20260101"}),
                         "x/model-a")


class T2LegacyMode(Legacy):
    def test_rollback_v51(self):
        s = self.sel
        self.assertEqual(s.SELECTION_MODE, "5.1")
        self.assertIs(s.score_role, s._v51_score_role)
        self.assertIs(s.choose_main, s._v51_choose_main)
        self.assertIs(s.choose_moa, s._v51_choose_moa)
        self.assertIs(s.choose_fallbacks, s._v51_choose_fallbacks)
        self.assertEqual(s.SOURCE_BONUS["cloudflare"], 3.0)      # infra mantém a tabela dela


class T3GoldenV52(Base):
    def test_selection_matches_golden(self):
        main, moa, fbs, refs = self.select(self.pool())
        exp = FIXTURE["expected_v52"]
        self.assertEqual(main["_model_id"], exp["main"])
        self.assertEqual(moa["_model_id"], exp["moa"])
        self.assertEqual([[f["_model_id"], f["_fallback_profile"]] for f in fbs], exp["fallbacks"])
        self.assertEqual([r["_model_id"] for r in refs], exp["refs"])

    def test_order_independent(self):
        """A1 corrigido: a seleção COMPLETA não depende da ordem do catálogo."""
        want = self.ids(self.select(self.pool()))
        for seed in range(30):
            self.assertEqual(self.ids(self.select(self.shuffled(seed))), want, f"seed={seed}")


class T3GoldenLegacy(Legacy):
    def test_selection_matches_integrated_golden(self):
        main, moa, fbs, refs = self.select(self.pool())
        exp = FIXTURE["expected_v51"]
        self.assertEqual(main["_model_id"], exp["main"])
        self.assertEqual(moa["_model_id"], exp["moa"])
        self.assertEqual([[f["_model_id"], f["_fallback_profile"]] for f in fbs], exp["fallbacks"])
        self.assertEqual([r["_model_id"] for r in refs], exp["refs"])

    def test_score_role_matches_golden(self):
        pool = self.pool()
        for key, want in FIXTURE["expected_v51"]["score_role"].items():
            mid, src, role = key.split("|")
            m = next(x for x in pool if x["_model_id"] == mid and x["_source"] == src)
            self.assertAlmostEqual(self.sel.score_role(m, role), want, places=6, msg=key)

    @unittest.expectedFailure
    def test_order_independent_v51(self):
        """Defeito A1 da V5.1 (mantida só como rollback): depende da ordem do catálogo."""
        want = self.ids(self.select(self.pool()))
        for seed in range(30):
            self.assertEqual(self.ids(self.select(self.shuffled(seed))), want)


class T4Invariants(Base):
    def test_no_model_in_two_roles_across_providers(self):
        """A9: mesma LLM via OpenRouter e NVIDIA não ocupa dois papéis."""
        c = self.sel.canonical_family
        for seed in range(30):
            sel = self.select(self.shuffled(seed))
            main, moa, fbs, refs = sel
            fams = [c(x["_family"]) for x in [main, moa] + fbs + refs]
            self.assertEqual(len(fams), len(set(fams)), (seed, fams))

    def test_fallbacks_avoid_primary_and_repeated_providers(self):
        """A7/A13: fallbacks em provedores diferentes entre si e do MAIN (há alternativas)."""
        main, _, fbs, _ = self.select(self.pool())
        srcs = [f["_source"] for f in fbs]
        self.assertEqual(len(srcs), len(set(srcs)), srcs)
        self.assertNotIn(main["_source"], srcs)

    def test_uses_artificial_analysis(self):
        """A2: com AA ativa, o MAIN é o de maior score AA-ponderado (não heurística pura)."""
        pool = self.pool()
        main = self.sel.choose_main(pool)
        self.assertTrue(main.get("_aa"), main["_model_id"])
        self.sel._AA_STATUS = {"used": False}
        no_aa = [dict(m, _aa=None) for m in self.pool()]
        self.sel._AA_STATUS = {"used": False}
        self.assertNotEqual(self.sel.choose_main(no_aa)["_model_id"], main["_model_id"])

    def test_reliability_changes_choice(self):
        """A3: MAIN com falhas recentes + latência alta perde a vaga."""
        main = self.sel.choose_main(self.pool())
        rel = {self.sel._rel_key(main): {"fails": 2, "ema_ms": 30000}}
        self.assertNotEqual(self.sel.choose_main(self.pool(rel=rel))["_model_id"], main["_model_id"])

    def test_fallback_count_and_profiles(self):
        _, _, fbs, _ = self.select(self.pool())
        self.assertEqual(len(fbs), self.sel.FALLBACK_COUNT)
        self.assertEqual([f["_fallback_profile"] for f in fbs], ["coding-agent", "reasoning", "long-context"])

    def test_empty_and_single_pool(self):
        s = self.sel
        self.assertIsNone(s.choose_main([]))
        one = self.pool()[:1]
        self.assertEqual(s.choose_main(one)["_model_id"], one[0]["_model_id"])
        self.assertIsNone(s.choose_moa(one, {one[0]["_family"]}, {one[0]["_source"]}))
        self.assertEqual(s.choose_fallbacks(one, {one[0]["_family"]}, set()), [])

    def test_input_not_mutated(self):
        p = self.pool(); before = copy.deepcopy(p)
        self.select(p)
        self.assertEqual(p, before)


class T8V524Corrections(Base):
    """Regressões B1-B4 da rodada LIVE V5.2.3."""

    # Corpo REAL (sanitizado) do gemini-2.5-flash na rodada LIVE de 01/12/2026: modelo de
    # raciocínio truncado por max_tokens=8 — content ausente, completion_tokens=0, mas
    # total_tokens > prompt_tokens (os tokens foram gastos no raciocínio oculto).
    GEMINI_LENGTH = {"choices": [{"finish_reason": "length", "index": 0, "message": {"role": "assistant"}}],
                     "created": 1796166181, "id": "xxxxxxxx", "model": "gemini-2.5-flash",
                     "object": "chat.completion",
                     "usage": {"completion_tokens": 0, "prompt_tokens": 2, "total_tokens": 6}}

    def validate(self, body):
        """validate_chat_completion(raw: bytes) -> (ok, motivo). Devolve SÓ o veredito:
        assertTrue na tupla passaria sempre (tupla não vazia é verdadeira)."""
        ok, why = self.sel.validate_chat_completion(json.dumps(body).encode("utf-8"))
        self.assertIsInstance(ok, bool)
        return ok

    def test_b1_accepts_length_when_usage_proves_generated_tokens(self):
        self.assertIs(self.validate(self.GEMINI_LENGTH), True)

    def test_b1_rejects_length_without_generated_tokens(self):
        body = copy.deepcopy(self.GEMINI_LENGTH)
        body["usage"]["total_tokens"] = body["usage"]["prompt_tokens"]
        self.assertIs(self.validate(body), False)

    def test_b1_still_rejects_empty_stop_and_choice_without_message(self):
        stop = copy.deepcopy(self.GEMINI_LENGTH)
        stop["choices"][0]["finish_reason"] = "stop"
        self.assertIs(self.validate(stop), False)
        no_msg = copy.deepcopy(self.GEMINI_LENGTH)
        del no_msg["choices"][0]["message"]
        self.assertIs(self.validate(no_msg), False)

    def test_b2_empty_refs_clear_stale_config_references(self):
        config = {
            "moa": {
                "reference_models": [{"model": "stale-ref", "provider": "old"}],
                "presets": {"default": {"reference_models": [{"model": "stale-ref", "provider": "old"}]}},
            }
        }
        result = self.sel.apply_config(config, self.pool()[0], None, [], moa_refs=[])
        self.assertEqual(result["moa"]["reference_models"], [])
        self.assertEqual(result["moa"]["presets"]["default"]["reference_models"], [])

    def warnings_for(self, *counts):
        """Avisos emitidos por warn_empty_moa_references(count) numa rodada nova."""
        self.sel.begin_round()
        previous_disable = logging.root.manager.disable
        logging.disable(logging.NOTSET)
        try:
            with self.assertLogs(level="WARNING") as logs:
                logging.warning("sentinela")
                for c in counts:
                    self.sel.warn_empty_moa_references(c)
        finally:
            logging.disable(previous_disable)
            self.sel.end_round()
        return logs.output[1:]

    def test_b3_logs_when_final_moa_reference_list_is_empty(self):
        self.assertEqual(self.warnings_for(0), [
            "WARNING:root:MoA sem modelos de referência aprovados. Agregador operará sem referências."
        ])

    def test_b3_partial_and_complete_reference_lists(self):
        partial = self.warnings_for(1)
        self.assertEqual(len(partial), 1)
        self.assertIn("1/2", partial[0])
        self.assertNotIn("sem modelos de referência", partial[0])
        self.assertEqual(self.warnings_for(2), [])

    def test_b3_warns_once_per_round(self):
        self.assertEqual(len(self.warnings_for(0, 0, 1)), 1)
        self.assertEqual(len(self.warnings_for(0)), 1)  # begin_round() zera a flag

    def test_b4_rejected_families_are_not_reselected_as_moa_references(self):
        s = self.sel
        models = self.pool()
        main = s.choose_main(models)
        moa = s.choose_moa(models, {main["_family"]}, {main["_source"]})
        baseline = s.choose_moa_references(
            models, {main["_family"], moa["_family"]}, {main["_source"], moa["_source"]}, count=1
        )
        self.assertEqual(len(baseline), 1)
        s._ROUND_REJECTED_FAMILIES = {baseline[0]["_family"]}
        try:
            selected = s.choose_moa_references(
                models, {main["_family"], moa["_family"]}, {main["_source"], moa["_source"]}, count=2
            )
        finally:
            s._ROUND_REJECTED_FAMILIES = set()
        self.assertNotIn(baseline[0]["_family"], {m["_family"] for m in selected})


class T7GoogleProbe(Base):
    """Bug herdado da V4 (achado A14): 429 do Google aprovava o probe (ok=True) e um
    MAIN fora do free tier ('limit: 0') era gravado no config.yaml."""

    def probe_with(self, status, body):
        import io
        import urllib.error
        s = self.sel
        m = next(x for x in self.pool() if x["_source"] == "google")
        saved = (s.urllib.request.urlopen, s._resolve_key, s.config_entry)

        def fake(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, status, "x", {}, io.BytesIO(body.encode()))
        s.urllib.request.urlopen = fake
        s._resolve_key = lambda _m: "test-key"
        s.config_entry = lambda _m: {"model": _m["_model_id"], "provider": "gemini", "base_url": "https://x"}
        s._PROBE_CACHE.clear()
        try:
            return m, s.probe_ok(m), dict(s._PROBE_CACHE.get(m["_model_id"], {}))
        finally:
            s.urllib.request.urlopen, s._resolve_key, s.config_entry = saved
            s._PROBE_CACHE.clear()

    def test_limit_zero_is_rejected_and_marked_not_free(self):
        m, ok, res = self.probe_with(429, '{"error": {"details": [{"limit": 0}]}} quota limit: 0')
        self.assertFalse(ok)
        self.assertTrue(res.get("not_free"))
        self.assertIn(m["_model_id"], json.loads(self.sel.NOT_FREE_FILE.read_text()))
        self.assertEqual(self.sel._REL, {})          # cota não conta como falha

    def test_daily_quota_429_is_rejected_without_reliability_failure(self):
        _, ok, res = self.probe_with(429, '{"error": "RESOURCE_EXHAUSTED", "limit": 250}')
        self.assertFalse(ok)
        self.assertTrue(res.get("quota_exhausted"))
        self.assertFalse(res.get("not_free"))
        self.assertEqual(self.sel._REL, {})


class T5Codex(Base):
    def setUp(self):
        self.auth = self.home / "auth.json"
        self.cli = self.home / "no-codex-cli"
        self.auth.unlink(missing_ok=True)
        shutil.rmtree(self.cli, ignore_errors=True)
        self.sel._CODEX_STATUS.clear()
        self.sel.CODEX_REFRESH = False
        os.environ["CODEX_HOME"] = str(self.cli)

    def write_auth(self, providers_tok=None, pool_toks=(), bom=False):
        data = {"providers": {}, "credential_pool": {}}
        if providers_tok:
            data["providers"]["openai-codex"] = {"tokens": {"access_token": providers_tok, "refresh_token": "r"}}
        if pool_toks:
            data["credential_pool"]["openai-codex"] = [{"id": f"p{i}", "access_token": t}
                                                       for i, t in enumerate(pool_toks)]
        raw = json.dumps(data)
        self.auth.write_bytes((b"\xef\xbb\xbf" if bom else b"") + raw.encode())

    def test_valid_singleton(self):
        self.write_auth(jwt(3600, plan="plus"))
        tok, headers = self.sel._codex_token()
        self.assertEqual(headers["ChatGPT-Account-ID"], "acc-123")
        self.assertEqual(self.sel._CODEX_STATUS["plan"], "plus")
        self.assertEqual(self.sel._CODEX_STATUS["origin"], "auth.json:providers")

    def test_expired_singleton_falls_to_pool(self):
        self.write_auth(jwt(-10), pool_toks=[jwt(-5), jwt(7200)])
        self.assertIsNotNone(self.sel._codex_token())
        self.assertEqual(self.sel._CODEX_STATUS["origin"], "auth.json:pool:p1")

    def test_auth_json_with_bom(self):
        """Windows: auth.json com BOM era descartado pela V4 (json.loads falhava)."""
        self.write_auth(jwt(3600), bom=True)
        self.assertIsNotNone(self.sel._codex_token())

    def test_codex_cli_fallback(self):
        self.cli.mkdir()
        (self.cli / "auth.json").write_text(json.dumps({"tokens": {"access_token": jwt(3600)}}))
        self.assertIsNotNone(self.sel._codex_token())
        self.assertEqual(self.sel._CODEX_STATUS["origin"], "codex-cli")

    def test_expired_without_refresh_reports_reason(self):
        self.write_auth(jwt(100))  # < CODEX_TOKEN_SKEW_S
        self.assertIsNone(self.sel._codex_token())
        self.assertIn("expirado/expirando", self.sel._CODEX_STATUS["reason"])

    def test_missing_and_non_jwt(self):
        self.assertIsNone(self.sel._codex_token())
        self.assertIn("ausente", self.sel._CODEX_STATUS["reason"])
        self.write_auth("not-a-jwt")
        self.assertIsNone(self.sel._codex_token())
        self.assertIn("não é JWT", self.sel._CODEX_STATUS["reason"])

    def test_refresh_delegated_to_hermes_cli(self):
        """Token expirado + refresh ligado: chama `hermes auth refresh openai-codex`
        (fake no PATH, que regrava auth.json como o Hermes faria) e relê."""
        self.write_auth(jwt(-60))
        bindir = self.home / "bin"; bindir.mkdir(exist_ok=True)
        fake = bindir / "hermes"
        log = self.home / "hermes_calls.txt"
        fake.write_text(
            "#!/usr/bin/env python3\nimport json, os, sys\n"
            f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + ' HOME=' + os.environ['HERMES_HOME'] + '\\n')\n"
            f"p = os.path.join(os.environ['HERMES_HOME'], 'auth.json')\n"
            f"json.dump({{'providers': {{'openai-codex': {{'tokens': {{'access_token': {jwt(7200)!r}}}}}}}}}, open(p, 'w'))\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bindir}{os.pathsep}{old_path}"
        self.sel.CODEX_REFRESH = True
        try:
            self.assertIsNotNone(self.sel._codex_token())
        finally:
            os.environ["PATH"] = old_path
        calls = log.read_text()
        self.assertIn("auth refresh openai-codex", calls)
        self.assertIn(f"HOME={self.home}", calls)


class T6Wrapper(unittest.TestCase):
    def run_wrapper(self, selector_body: str):
        home = Path(tempfile.mkdtemp(prefix="t_v5_wrap_"))
        try:
            (home / "model-selector").mkdir()
            (home / "config.yaml").write_text("model:\n  default: old\n  provider: p\n")
            fake = home / "fake_selector.py"
            fake.write_text(selector_body)
            env = _clean_env(home)
            env["FREE_LLM_V5_SELECTOR"] = str(fake)
            p = subprocess.run([sys.executable, str(WRAPPER)], capture_output=True, text=True, env=env, timeout=60)
            return p.returncode, p.stdout, home
        finally:
            pass

    def test_default_points_to_unified_selector(self):
        self.assertIn('HERE / "hermes-free-model-selector-v5.py"', WRAPPER.read_text(encoding="utf-8"))

    def test_without_hermes_home_targets_owner_profile(self):
        """Instalado em <perfil>/scripts/ e sem HERMES_HOME: age no perfil dono, nunca no default."""
        prof = Path(tempfile.mkdtemp(prefix="t_v5_owner_"))
        try:
            (prof / "scripts").mkdir(); (prof / "model-selector").mkdir()
            (prof / "config.yaml").write_text("model:\n  default: x\n  provider: p\n")
            shutil.copy(WRAPPER, prof / "scripts" / WRAPPER.name)
            probe = prof / "seen_home.txt"
            (prof / "scripts" / "hermes-free-model-selector-v5.py").write_text(
                f"import os; open({str(probe)!r}, 'w').write(os.environ['HERMES_HOME'])\n")
            env = _clean_env(prof); env.pop("HERMES_HOME")
            subprocess.run([sys.executable, str(prof / "scripts" / WRAPPER.name)], env=env,
                           capture_output=True, text=True, timeout=60)
            self.assertEqual(Path(probe.read_text()), prof)
        finally:
            shutil.rmtree(prof, ignore_errors=True)

    def test_success_reports_selection(self):
        body = ("import json, os, pathlib\n"
                "h = pathlib.Path(os.environ['HERMES_HOME'])\n"
                "(h/'config.yaml').write_text('model:\\n  default: m1\\n  provider: nvidia\\n'\n"
                "  'moa:\\n  aggregator: {model: a1, provider: google}\\n'\n"
                "  'fallback_providers:\\n- {model: f1, provider: cloudflare}\\n')\n"
                "(h/'model-selector'/'state.json').write_text(json.dumps({'main': {'model': 'm1', 'provider': 'nvidia'},"
                " 'moa': {'model': 'a1', 'provider': 'google'}, 'fallbacks': [{'model': 'f1', 'provider': 'cloudflare'}]}))\n")
        rc, out, home = self.run_wrapper(body)
        self.assertEqual(rc, 0, out)
        self.assertIn("TROCOU modelos", out)
        self.assertIn("MAIN: m1 (nvidia)", out)
        self.assertIn("FB1: f1 (cloudflare)", out)
        shutil.rmtree(home, ignore_errors=True)

    def test_state_not_updated_is_failure(self):
        rc, out, home = self.run_wrapper("print('nada')\n")
        self.assertEqual(rc, 3, out)
        self.assertIn("state.json não foi atualizado", out)
        shutil.rmtree(home, ignore_errors=True)

    def test_audit_block_is_reported(self):
        rc, out, home = self.run_wrapper("raise SystemExit(4)\n")
        self.assertEqual(rc, 4, out)
        self.assertIn("BLOQUEADO", out)
        self.assertIn("config NÃO alterado", out)
        shutil.rmtree(home, ignore_errors=True)


class T7AuditGate(Base):
    """Sem benchmark AA atual a seleção não é auditável: trava antes de gravar config."""

    def run_main(self, status, *argv):
        from unittest import mock
        cfg = self.home / "config.yaml"
        cfg.write_text("model:\n  default: antes\n  provider: p\n", encoding="utf-8")
        with mock.patch.object(self.sel, "collect_models", return_value=self.pool()), \
             mock.patch.object(self.sel.aa_scores, "annotate", return_value=status), \
             mock.patch.object(self.sel.benchlm_scores, "annotate",
                               return_value={"used": False, "origin": "teste", "matched": 0,
                                             "added": 0}), \
             mock.patch.object(sys, "argv", ["sel", *argv]):
            rc = self.sel.main()
        return rc, cfg.read_text(encoding="utf-8")

    def test_stale_cache_blocks_without_writing(self):
        status = {"used": True, "origin": "cache-velho (API falhou: HTTP Error 410: Gone)",
                  "matched": 14, "total": 57}
        rc, cfg = self.run_main(status, "--force", "--no-restart")
        self.assertEqual(rc, self.sel.EXIT_AUDIT_BLOCKED)
        self.assertIn("default: antes", cfg)

    def test_missing_key_blocks(self):
        status = {"used": False, "origin": "sem ARTIFICIAL_ANALYSIS_API_KEY no .env",
                  "matched": 0, "total": 57}
        rc, cfg = self.run_main(status, "--force", "--no-restart")
        self.assertEqual(rc, self.sel.EXIT_AUDIT_BLOCKED)
        self.assertIn("default: antes", cfg)

    def test_gate_verdicts(self):
        g = self.sel.audit_gate
        self.assertIsNone(g({"origin": "api", "matched": 20, "total": 57}))
        self.assertIsNone(g({"origin": "cache", "matched": 5, "total": 57}))
        self.assertIsNotNone(g({"origin": "api", "matched": 2, "total": 57}))
        self.assertIsNotNone(g({"origin": "API da AA falhou: 401", "matched": 0, "total": 57}))


class T9FreeGate(Base):
    """Nada vai para o config sem regra de free conhecida e probe aprovado nesta execução."""

    def setUp(self):
        self.sel._PROBE_PASSED.clear()
        self.paid = {"_model_id": "gemini-4-neon", "_source": "google"}
        self.free = {"_model_id": "tencent/hy4-flash:free", "_source": "openrouter"}

    def test_unprobed_model_blocks(self):
        self.sel._PROBE_PASSED.add(self.free["_model_id"])
        reason = self.sel.free_gate(False, self.free, self.paid)
        self.assertIn("gemini-4-neon", reason)

    def test_all_probed_free_passes(self):
        self.sel._PROBE_PASSED.update({self.free["_model_id"], self.paid["_model_id"]})
        self.assertIsNone(self.sel.free_gate(False, self.free, self.paid, None))

    def test_skip_probe_blocks(self):
        self.sel._PROBE_PASSED.add(self.free["_model_id"])
        self.assertIsNotNone(self.sel.free_gate(True, self.free))

    def test_unknown_source_blocks(self):
        odd = {"_model_id": "x/pago", "_source": "desconhecida"}
        self.sel._PROBE_PASSED.add(odd["_model_id"])
        self.assertIn("sem regra de free", self.sel.free_gate(False, odd))

    def test_google_limit_zero_never_passes_probe(self):
        from unittest import mock
        import urllib.error, io
        err = urllib.error.HTTPError("u", 429, "x", {}, io.BytesIO(
            b'{"error":{"message":"Quota exceeded ... limit: 0"}}'))
        m = {"_model_id": "gemini-4-carbon", "_source": "google", "_family": "g4c",
             "_context": 1, "_caps": {}}
        with mock.patch.object(self.sel.urllib.request, "urlopen", side_effect=err), \
             mock.patch.object(self.sel, "google_key", return_value="k" * 30), \
             mock.patch.object(self.sel, "mark_not_free") as marked:
            self.sel._PROBE_CACHE.pop("gemini-4-carbon", None)
            self.assertFalse(self.sel.probe_ok(m))
        marked.assert_called_once()          # passou pelo ramo "limit: 0" (pago)
        self.assertIsNotNone(self.sel.free_gate(False, m))


class T8BenchLM(unittest.TestCase):
    """BenchLM complementa a AA: preenche lacunas, entra na média, falha não bloqueia."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(SCRIPTS))
        import benchlm_scores
        cls.b = benchlm_scores
        row = lambda slug, name, s, ev="supported": {"slug": slug, "canonicalModelKey": slug,
                                                     "model": name, "displayScore": s,
                                                     "evidenceStatus": ev}
        cls.data = {"items": [row("gemini-4-neon", "Gemini 4 Neon", 90.0),
                              row("gemini-3-7-flash", "Gemini 3.7 Flash", 45.0, "estimated")],
                    "categories": {"coding": [row("gemini-4-neon", "Gemini 4 Neon", 80.0)],
                                   "agentic": []}}

    def models(self):
        return [{"_model_id": "gemini-4-neon", "_aa": {"intel": 60.0, "coding": 60.0,
                                                      "agentic": 60.0, "aa_name": "Neon"}},
                {"_model_id": "gemini-3.7-flash"},
                {"_model_id": "modelo-desconhecido"}]

    def run_annotate(self, data):
        from unittest import mock
        ms = self.models()
        with mock.patch.object(self.b, "load", return_value=(data, "download")):
            st = self.b.annotate(ms, Path(tempfile.gettempdir()))
        return ms, st

    def test_fills_gap_and_averages(self):
        ms, st = self.run_annotate(self.data)
        neon, flash, unknown = ms
        self.assertEqual(neon["_aa"]["sources"], ["aa", "benchlm"])
        self.assertEqual(neon["_aa"]["intel"], 80.0)       # 0.5*60 + 0.5*100
        self.assertEqual(neon["_aa"]["coding"], 80.0)      # 0.5*60 + 0.5*100 (categoria)
        self.assertEqual(flash["_aa"]["sources"], ["benchlm"])
        self.assertEqual(flash["_aa"]["intel"], 50.0)      # 45/90 normalizado
        self.assertIsNone(unknown["_aa"])
        self.assertEqual((st["matched"], st["added"]), (2, 1))

    def test_estimated_weighs_less(self):
        aa = {"intel": 40.0, "coding": 40.0, "agentic": 40.0, "aa_name": "x"}
        blm = {"intel": 80.0, "coding": 80.0, "agentic": 80.0, "blm_name": "x",
               "evidence": "estimated"}
        self.assertEqual(self.b.merge(aa, blm)["intel"], 50.0)   # 0.75*40 + 0.25*80

    def test_unavailable_keeps_aa_only(self):
        from unittest import mock
        ms = self.models()
        with mock.patch.object(self.b, "load", return_value=(None, "BenchLM indisponível")):
            st = self.b.annotate(ms, Path(tempfile.gettempdir()))
        self.assertFalse(st["used"])
        self.assertEqual(ms[0]["_aa"]["intel"], 60.0)
        self.assertEqual(ms[0]["_aa"]["sources"], ["aa"])
        self.assertIsNone(ms[1].get("_aa"))


class T10DryRunBenchmarkCaches(unittest.TestCase):
    """R9: --dry-run não grava aa_cache.json nem benchlm_cache.json (download ok, disco intacto)."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(SCRIPTS))
        import aa_scores
        import benchlm_scores
        cls.aa, cls.b = aa_scores, benchlm_scores

    def setUp(self):
        self.state = Path(tempfile.mkdtemp(prefix="t_v5_dryrun_"))
        self.addCleanup(shutil.rmtree, self.state, True)

    def annotate_both(self, read_only):
        from unittest import mock
        with mock.patch.object(self.aa, "_fetch", return_value=[]), \
             mock.patch.object(self.b, "_fetch", return_value={"items": [], "categories": {}}), \
             mock.patch.dict(os.environ, {"ARTIFICIAL_ANALYSIS_API_KEY": "k"}):
            self.aa.annotate([], self.state, read_only=read_only)
            self.b.annotate([], self.state, read_only=read_only)
        return sorted(p.name for p in self.state.iterdir())

    def test_read_only_leaves_state_dir_untouched(self):
        self.assertEqual(self.annotate_both(read_only=True), [])

    def test_real_run_still_writes_caches(self):
        self.assertEqual(self.annotate_both(read_only=False), ["aa_cache.json", "benchlm_cache.json"])




class T11SourceBreaker(Base):
    """V5.2.5: disjuntor por fonte. Falhas REAIS (503, timeout...) de uma fonte em
    BREAKER_SOURCES desligam a fonte na rodada; reprovação "não é free" (Google limit 0,
    Cloudflare 5035) não conta para o disjuntor nem gasta tentativa do papel."""

    OK = {"ok": True, "http_status": 200, "latency_ms": 100}
    DOWN = {"ok": False, "http_status": 503, "reason": "HTTP 503"}
    PAID = {"ok": False, "http_status": 429, "not_free": True,
            "reason": "google: fora do free tier (limit 0)"}

    def setUp(self):
        for s in (self.sel._SOURCE_FAILS, self.sel._ROUND_DEAD_SOURCES, self.sel._LAST_PROBE,
                  self.sel._PROBE_PASSED, self.sel._ROUND_REJECTED_FAMILIES):
            s.clear()
        self.sel._PROBE_REJECTIONS.clear()

    @staticmethod
    def m(i, src="google"):
        return {"_model_id": f"{src}-m{i}", "_source": src, "_family": f"{src}-fam{i}"}

    def probe(self, model, res):
        from unittest import mock
        with mock.patch.object(self.sel, "warmup_model", return_value=dict(res)), \
             mock.patch.object(self.sel, "record_reliability"):
            return self.sel.probe_ok(model)

    # --- unidade: probe_ok alimenta o disjuntor -----------------------------------------
    def test_defaults(self):
        self.assertEqual(self.sel.SOURCE_FAIL_LIMIT, 2)
        self.assertEqual(self.sel.BREAKER_SOURCES, {"google"})

    def test_real_failures_trip_breaker_at_limit(self):
        self.assertFalse(self.probe(self.m(1), self.DOWN))
        self.assertNotIn("google", self.sel._ROUND_DEAD_SOURCES)
        self.assertFalse(self.probe(self.m(2), self.DOWN))
        self.assertIn("google", self.sel._ROUND_DEAD_SOURCES)
        self.assertEqual(self.sel._SOURCE_FAILS["google"], 2)

    def test_not_free_never_trips_breaker(self):
        for i in range(5):
            self.assertFalse(self.probe(self.m(i), self.PAID))
        self.assertNotIn("google", self.sel._ROUND_DEAD_SOURCES)
        self.assertEqual(self.sel._SOURCE_FAILS.get("google", 0), 0)

    def test_source_outside_breaker_list_never_trips(self):
        for i in range(5):
            self.assertFalse(self.probe(self.m(i, "openrouter"), self.DOWN))
        self.assertNotIn("openrouter", self.sel._ROUND_DEAD_SOURCES)

    def test_probe_exception_counts_as_real_failure(self):
        from unittest import mock
        with mock.patch.object(self.sel, "warmup_model", side_effect=RuntimeError("boom")), \
             mock.patch.object(self.sel, "record_reliability"):
            self.assertFalse(self.sel.probe_ok(self.m(1)))
            self.assertFalse(self.sel.probe_ok(self.m(2)))
        self.assertIn("google", self.sel._ROUND_DEAD_SOURCES)

    def test_counts_as_attempt(self):
        self.probe(self.m(1), self.PAID)
        self.assertFalse(self.sel._counts_as_attempt())
        self.probe(self.m(2), self.DOWN)
        self.assertTrue(self.sel._counts_as_attempt())

    def test_alive_drops_dead_sources_and_families(self):
        pool = [self.m(1), self.m(2), self.m(3, "nvidia"), self.m(4, "nvidia")]
        self.sel._ROUND_DEAD_SOURCES.add("google")
        alive = self.sel._alive(pool, {"nvidia-fam4"})
        self.assertEqual([x["_model_id"] for x in alive], ["nvidia-m3"])

    # --- integração: rodada completa (--dry-run, sem rede) ------------------------------
    def run_round(self, probe_result):
        """probe_result(model) -> resultado do probe. Devolve (rc, probes [(fonte, id)]).
        SOURCE_BONUS põe os Google no topo do ranking, para serem sondados primeiro."""
        from unittest import mock
        calls = []

        def fake_warmup(label, model, timeout_s=15, **kw):
            if label == "probe":
                calls.append((model["_source"], model["_model_id"]))
            return dict(probe_result(model))

        (self.home / "config.yaml").write_text(
            "model:\n  default: antes\n  provider: p\n", encoding="utf-8")
        pool = self.pool()
        for m in pool:  # o fixture guarda só o resultado da seleção; enrich() põe _provider
            m.setdefault("_provider", "custom" if m["_source"] == "nous" else m["_source"])
        with mock.patch.object(self.sel, "collect_models", return_value=pool), \
             mock.patch.object(self.sel, "_load_not_free", return_value={}), \
             mock.patch.object(self.sel, "warmup_model", side_effect=fake_warmup), \
             mock.patch.dict(self.sel.SOURCE_BONUS, {"google": 1000}), \
             mock.patch.object(self.sel.aa_scores, "annotate",
                               return_value={"used": True, "origin": "api", "matched": 40,
                                             "total": 57}), \
             mock.patch.object(self.sel.benchlm_scores, "annotate",
                               return_value={"used": False, "origin": "teste", "matched": 0,
                                             "added": 0}), \
             mock.patch.object(sys, "argv", ["sel", "--dry-run", "--force"]), \
             contextlib.redirect_stdout(io.StringIO()):
            rc = self.sel.main()
        return rc, calls

    def by_source(self, google_res):
        return lambda m: google_res if m["_source"] == "google" else self.OK

    def test_round_survives_google_outage(self):
        rc, calls = self.run_round(self.by_source(self.DOWN))
        self.assertEqual(rc, 0)
        self.assertIn("google", self.sel._ROUND_DEAD_SOURCES)
        # desligada a fonte, nenhum outro Google é sondado (MAIN, MOA, fallbacks, refs)
        google = [c for c in calls if c[0] == "google"]
        self.assertEqual(len(google), self.sel.SOURCE_FAIL_LIMIT)
        self.assertTrue(any(c[0] != "google" for c in calls))

    def test_paid_google_does_not_trip_breaker_nor_spend_attempts(self):
        """Mais Google 'não free' que PROBE_MAX_ATTEMPTS no topo do ranking do MAIN:
        sem a V5.2.5 o MAIN esgotava as 8 tentativas e a rodada abortava (exit 3)."""
        rc, calls = self.run_round(self.by_source(self.PAID))
        self.assertEqual(rc, 0)
        self.assertNotIn("google", self.sel._ROUND_DEAD_SOURCES)
        google = [c for c in calls if c[0] == "google"]
        self.assertGreater(len(google), self.sel.PROBE_MAX_ATTEMPTS)

    def test_main_still_fail_closed_when_everything_is_down(self):
        rc, _ = self.run_round(lambda m: self.DOWN)
        self.assertEqual(rc, self.sel.EXIT_SELECTION_ABORTED)


LIVE_DAY = json.loads((HERE / "fixtures" / "live_20261201.json").read_text(encoding="utf-8"))


class T12V526Interactions(Base):
    """V5.2.6 — correções B2-B10 e suas interações, sobre o dia REAL de 01/12/2026
    (fixtures/live_20261201.json: pool após quarentena, anotado com AA/BenchLM, e o veredito
    real de cada um dos 58 probes da rodada LIVE). Invariantes checados em TODA rodada:
    nenhuma rota sondada 2x; toda entrada gravada pelo seletor foi aprovada no probe."""

    OK = {"ok": True, "http_status": 200, "latency_ms": 100}
    DOWN = {"ok": False, "http_status": 503, "reason": "HTTP 503"}
    VERDICT = {(v["source"], v["model"]): v["result"] for v in LIVE_DAY["verdicts"]}

    def setUp(self):
        ms = self.home / "model-selector"
        shutil.rmtree(ms, ignore_errors=True)
        ms.mkdir()
        for f in self.home.glob("config.yaml*"):
            f.unlink()

    def live(self, m):
        return dict(self.VERDICT.get((m["_source"], m["_model_id"]),
                                     {"ok": False, "reason": "sem veredito LIVE"}))

    def models(self):
        return copy.deepcopy(LIVE_DAY["models"])

    def entry(self, model_id):
        m = next(x for x in LIVE_DAY["models"] if x["_model_id"] == model_id)
        return {"provider": m["_provider"], "model": m["_model_id"], "base_url": "x"}

    def run_live(self, oracle, config, dry_run=False, budget=None, rel=None):
        """Rodada completa sem rede. oracle(model, calls) -> resultado do probe.
        Devolve (rc, calls, config_gravado|None, bytes_antes, bytes_depois, logs)."""
        from unittest import mock
        import yaml
        calls = []

        def fake_warmup(label, model, timeout_s=15, **kw):
            res = dict(oracle(model, calls))
            if label == "probe":
                calls.append((model["_source"], model["_model_id"], bool(res.get("ok"))))
            return res

        cfg = self.home / "config.yaml"
        cfg.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
        watched = [cfg] + [self.home / "model-selector" / n for n in
                           ("state.json", "history.jsonl", "reliability.json")]
        before = {p.name: p.read_bytes() for p in watched if p.exists()}
        argv = ["sel", "--force", "--no-restart"] + (["--dry-run"] if dry_run else [])
        patches = [
            mock.patch.object(self.sel, "collect_models", return_value=self.models()),
            mock.patch.object(self.sel, "_load_not_free", return_value={}),
            mock.patch.object(self.sel, "load_reliability", return_value=copy.deepcopy(rel or {})),
            mock.patch.object(self.sel, "warmup_model", side_effect=fake_warmup),
            mock.patch.object(self.sel.aa_scores, "annotate", return_value=dict(
                LIVE_DAY["aa_status"], total=len(LIVE_DAY["models"]))),
            mock.patch.object(self.sel.benchlm_scores, "annotate", return_value=dict(
                LIVE_DAY["benchlm_status"])),
            mock.patch.object(self.sel.subprocess, "run", side_effect=AssertionError("subprocess")),
            mock.patch.object(self.sel.os, "kill", side_effect=AssertionError("os.kill")),
            mock.patch.object(sys, "argv", argv),
        ]
        if budget is not None:
            patches.append(mock.patch.object(self.sel, "PROBE_ROUND_BUDGET", budget))
        previous_disable = logging.root.manager.disable
        logging.disable(logging.NOTSET)
        try:
            with contextlib.ExitStack() as st:
                for p in patches:
                    st.enter_context(p)
                logs = st.enter_context(self.assertLogs(level="INFO"))
                st.enter_context(contextlib.redirect_stdout(io.StringIO()))
                logging.info("início")
                rc = self.sel.main()
        finally:
            logging.disable(previous_disable)
        after = {p.name: p.read_bytes() for p in watched if p.exists()}
        # Só uma rodada que GRAVOU (rc 0 fora do dry-run) tem config novo a verificar; em
        # abort o contrato é o arquivo intacto (before == after, checado pelos testes).
        written = (yaml.safe_load(cfg.read_text(encoding="utf-8"))
                   if rc == 0 and not dry_run else None)
        self.assert_invariants(calls, written)
        return rc, calls, written, before, after, logs.output

    def assert_invariants(self, calls, written):
        routes = [(s, m) for s, m, _ in calls]
        self.assertEqual(len(routes), len(set(routes)), f"rota sondada 2x: {routes}")
        if written is None:
            return
        approved = {m for _, m, ok in calls if ok}
        for role, e in self.sel._selector_entries(written, include_refs=True):
            if e.get("model") in ("antes",):
                continue
            self.assertIn(e.get("model"), approved, f"{role} gravado sem aprovação no probe")

    @staticmethod
    def refs(cfg):
        moa = cfg.get("moa") or {}
        preset = ((moa.get("presets") or {}).get("default") or {})
        return ([r["model"] for r in moa.get("reference_models") or []],
                [r["model"] for r in preset.get("reference_models") or []])

    BASE_CFG = {"model": {"default": "antes", "provider": "p"}}

    # --- B5 / B4 / B6 / B8 no dia real -----------------------------------------------------
    def test_c6_live_day_fills_all_fallbacks(self):
        """B5: no dia real de 01/12 a V5.2.3 abortou (exit 3, rodada LIVE) e, com os mesmos
        vereditos offline, a V5.2.5 grava só 2 fallbacks e sonda uma rota 2x. Agora completa
        os 3 fallbacks, todos aprovados."""
        rc, calls, cfg, *_ = self.run_live(lambda m, c: self.live(m), dict(self.BASE_CFG))
        self.assertEqual(rc, 0)
        fbs = cfg["fallback_providers"]
        self.assertEqual(len(fbs), self.sel.FALLBACK_COUNT)
        fams = [self.sel._entry_family(e, self.models()) for e in fbs]
        main_fam = self.sel._entry_family({"model": cfg["model"]["default"],
                                           "provider": cfg["model"]["provider"]}, self.models())
        self.assertEqual(len(set(fams)), len(fams))
        self.assertNotIn(main_fam, fams)
        self.assertLessEqual(len(calls), self.sel.PROBE_ROUND_BUDGET)

    def test_c9_cloudflare_4006_cuts_the_source(self):
        """B8: o 4006 é cota da CONTA — depois do 1º 4006 nenhuma rota Cloudflare é sondada
        na rodada (403/400 de um modelo específico continuam sendo falhas só daquele modelo)."""
        rc, calls, *_ = self.run_live(lambda m, c: self.live(m), dict(self.BASE_CFG), dry_run=True)
        self.assertEqual(rc, 0)
        cf = [m for s, m, _ in calls if s == "cloudflare"]
        first_4006 = next(i for i, m in enumerate(cf)
                          if self.VERDICT[("cloudflare", m)].get("account_quota"))
        self.assertEqual(cf[first_4006 + 1:], [])
        self.assertIn("cloudflare", self.sel._ROUND_DEAD_SOURCES)

    def test_c14_moa_conflict_is_not_a_rejection(self):
        """B6: no dia real o MOA calculado (flint) virou o MAIN após os Gemini pagos; o conflito
        não pode gastar tentativa nem marcar a família do MAIN como reprovada."""
        rc, calls, cfg, _, _, logs = self.run_live(lambda m, c: self.live(m), dict(self.BASE_CFG))
        self.assertEqual(rc, 0)
        main = cfg["model"]["default"]
        self.assertFalse(self.sel.family_rejected(
            self.sel._entry_family({"model": main, "provider": cfg["model"]["provider"]}, self.models())))
        self.assertFalse([l for l in logs if "MOA " + main in l and "reprovado" in l], logs)
        self.assertEqual(sum(1 for _, m, _ in calls if m == main), 1)

    def test_c7_all_fallbacks_fail_aborts_without_writing(self):
        """B5 (segurança): só MAIN e MOA aprovam -> esgota os candidatos e aborta (exit 3)
        com config/state/history/reliability byte a byte, sem subprocesso nem kill."""
        def oracle(m, calls):
            r = self.live(m)
            if r.get("not_free") or r.get("account_quota"):
                return r
            return self.OK if sum(1 for *_, ok in calls if ok) < 2 else self.DOWN
        cfg = dict(self.BASE_CFG, fallback_providers=[self.entry("poolside/laguna-xs-2.1")])
        rc, calls, _, before, after, _ = self.run_live(oracle, cfg)
        self.assertEqual(rc, self.sel.EXIT_SELECTION_ABORTED)
        self.assertEqual(before, after)
        self.assertGreater(len(calls), 5)  # procurou além da 1ª leva antes de desistir

    def test_probe_budget_caps_http_calls(self):
        """D3: teto de probes por rodada; nada além dele, e nada sem probe é gravado."""
        rc, calls, *_ = self.run_live(lambda m, c: self.DOWN if m["_source"] == "nvidia" else self.live(m),
                                      dict(self.BASE_CFG), dry_run=True, budget=6)
        self.assertLessEqual(len(calls), 6)
        self.assertIn(rc, (0, self.sel.EXIT_SELECTION_ABORTED))

    # --- B2 x B3: refs antigas revalidadas ------------------------------------------------
    def refs_oracle(self, good_old, bad_old):
        """MAIN/MOA/fallbacks aprovam (5 primeiros sucessos); toda ref NOVA reprova; ref
        antiga 'good_old' aprova e 'bad_old' reprova."""
        def oracle(m, calls):
            r = self.live(m)
            if m["_model_id"] in good_old:
                return self.OK
            if m["_model_id"] in bad_old or r.get("not_free") or r.get("account_quota"):
                return self.DOWN if m["_model_id"] in bad_old else r
            return self.OK if sum(1 for *_, ok in calls if ok) < 5 else self.DOWN
        return oracle

    def cfg_with_refs(self, moa_refs, preset_refs):
        return dict(self.BASE_CFG, moa={
            "reference_models": [self.entry(r) for r in moa_refs],
            "presets": {"default": {"reference_models": [self.entry(r) for r in preset_refs]}}})

    def test_c1_old_refs_revalidated_kept_and_dropped(self):
        good, bad = "stepfun-ai/step-5-preview", "liquid/lfm-3-1.7b:free"
        rc, calls, cfg, *_ , logs = self.run_live(self.refs_oracle({good}, {bad}),
                                                  self.cfg_with_refs([good, bad], [good, bad]))
        self.assertEqual(rc, 0)
        moa_refs, preset_refs = self.refs(cfg)
        self.assertEqual(moa_refs, preset_refs)
        self.assertNotIn(bad, moa_refs)
        used_elsewhere = good in [f["model"] for f in cfg["fallback_providers"]]
        self.assertEqual(good in moa_refs, not used_elsewhere)
        self.assertEqual(sum(1 for _, m, _ in calls if m == bad), 1)
        if moa_refs == []:
            self.assertTrue(any(self.sel.MOA_NO_REFS_WARNING in l for l in logs))

    def test_c2_all_old_refs_fail_writes_empty_refs_and_warns(self):
        a, b = "stepfun-ai/step-5-preview", "liquid/lfm-3-1.7b:free"
        rc, calls, cfg, *_, logs = self.run_live(self.refs_oracle(set(), {a, b}),
                                                 self.cfg_with_refs([a, b], [a]))
        self.assertEqual(rc, 0)
        self.assertEqual(self.refs(cfg), ([], []))
        self.assertTrue(any(self.sel.MOA_NO_REFS_WARNING in l for l in logs), logs)

    def test_c3_divergent_holders_probed_once_written_identically(self):
        a, b = "stepfun-ai/step-5-preview", "nvidia/nemotron-3.5-bolt-e4b"
        rc, calls, cfg, *_ = self.run_live(self.refs_oracle({a, b}, set()),
                                           self.cfg_with_refs([a], [b]))
        self.assertEqual(rc, 0)
        moa_refs, preset_refs = self.refs(cfg)
        self.assertEqual(moa_refs, preset_refs)
        for m in (a, b):
            self.assertLessEqual(sum(1 for _, x, _ in calls if x == m), 1)

    def test_c4_old_ref_of_rejected_family_is_not_probed_again(self):
        """B2 x B4: ref antiga cuja família já reprovou nesta rodada (aqui o MAIN Gemini pago)
        sai sem novo probe."""
        rejected = "gemini-4-neon"
        rc, calls, cfg, *_ = self.run_live(lambda m, c: self.live(m), self.cfg_with_refs([rejected], []))
        self.assertEqual(rc, 0)
        self.assertEqual(sum(1 for _, m, _ in calls if m == rejected), 1)
        self.assertNotIn(rejected, self.refs(cfg)[0])

    # --- B9: legado só como candidato sondado ---------------------------------------------
    def test_c8_legacy_fallback_never_written_untested_and_never_blocks(self):
        """B9: com 1 fallback aprovado + legado elegível a V5.2.5 bloqueava a rodada (exit 4).
        Agora o legado é só mais um candidato: nunca gravado sem probe, nunca bloqueia."""
        legacy = "nvidia/nemotron-3.5-super-vl-120b-a12b"

        def oracle(m, calls):
            r = self.live(m)
            if m["_model_id"] == legacy or r.get("not_free") or r.get("account_quota"):
                return self.DOWN if m["_model_id"] == legacy else r
            return self.OK if sum(1 for *_, ok in calls if ok) < 3 else self.DOWN
        cfg = dict(self.BASE_CFG, fallback_providers=[self.entry(legacy)])
        rc, calls, written, *_ = self.run_live(oracle, cfg)
        self.assertEqual(rc, 0)
        self.assertNotIn(legacy, [f["model"] for f in written["fallback_providers"]])
        self.assertGreaterEqual(len(written["fallback_providers"]), 1)

    # --- B10 / I3 / S1 / gate (unidade) ----------------------------------------------------
    def google(self, i=1):
        return {"_model_id": f"gemini-x{i}", "_source": "google", "_family": f"gemini-x{i}",
                "_provider": "google"}

    def test_c10_route_probed_once_per_round(self):
        from unittest import mock
        s = self.sel
        quota = {"ok": False, "http_status": 429, "quota_exhausted": True,
                 "reason": "google: cota diária esgotada (429)"}
        with mock.patch.object(s, "warmup_model", return_value=dict(quota)) as w, \
             mock.patch.object(s, "record_reliability") as rr:
            s.begin_round()
            try:
                self.assertFalse(s.probe_ok(self.google()))
                self.assertFalse(s.probe_ok(self.google()))
            finally:
                s.end_round()
        self.assertEqual(w.call_count, 1)
        self.assertEqual(s._SOURCE_FAILS.get("google"), 1)
        self.assertNotIn("google", s._ROUND_DEAD_SOURCES)
        rr.assert_not_called()  # cota não conta para a quarentena

    def test_c10_cached_google_result_never_feeds_breaker(self):
        """B10 fora de rodada: o replay do _PROBE_CACHE não é uma nova falha real."""
        from unittest import mock
        import urllib.error
        s = self.sel
        s.begin_round(); s.end_round()

        def http_429(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 429, "x", {}, io.BytesIO(b'{"limit": 20}'))
        with mock.patch.object(s.urllib.request, "urlopen", side_effect=http_429) as u, \
             mock.patch.object(s, "_resolve_key", return_value="k"), \
             mock.patch.object(s, "config_entry", return_value={"model": "gemini-x1", "provider": "google",
                                                                "base_url": "https://x"}), \
             mock.patch.object(s, "record_reliability") as rr:
            s.probe_ok(self.google())
            s.probe_ok(self.google())
        self.assertEqual(u.call_count, 1)
        self.assertEqual(s._SOURCE_FAILS.get("google"), 1)
        self.assertEqual(rr.call_count, 0)

    def test_c11_missing_credential_kills_source_without_rejecting_family(self):
        from unittest import mock
        s = self.sel
        with mock.patch.object(s, "_resolve_key", return_value=None), \
             mock.patch.object(s, "config_entry", return_value={"model": "gemini-x1", "provider": "google",
                                                                "base_url": "https://x"}), \
             mock.patch.object(s, "record_reliability") as rr:
            s.begin_round()
            try:
                self.assertFalse(s.probe_ok(self.google(1)))
                self.assertFalse(s._counts_as_attempt())
                self.assertFalse(s.probe_ok(self.google(2)))
            finally:
                s.end_round()
        self.assertIn("google", s._ROUND_DEAD_SOURCES)
        self.assertFalse(s.family_rejected("gemini-x1"))
        self.assertEqual(s._SOURCE_FAILS.get("google", 0), 0)
        rr.assert_not_called()

    def test_c12_final_gate_blocks_any_unprobed_entry(self):
        from unittest import mock
        s = self.sel
        models = self.models()
        a, b, c = (models[0], models[1], models[2])
        entry = lambda m: {"provider": m["_provider"], "model": m["_model_id"], "base_url": "x"}
        cfg = {"model": {"default": a["_model_id"], "provider": a["_provider"]},
               "moa": {"aggregator": entry(b), "reference_models": [],
                       "presets": {"default": {"aggregator": entry(b), "reference_models": []}}},
               "auxiliary": {"moa_aggregator": entry(b), "moa_reference": entry(b)},
               "fallback_providers": [entry(c)]}
        with mock.patch.object(s, "warmup_model", return_value=dict(self.OK)), \
             mock.patch.object(s, "record_reliability"):
            s.begin_round()
            try:
                for m in (a, b, c):
                    s.probe_ok(m)
                self.assertIsNone(s.final_probe_gate(cfg, models, False))
                bad = copy.deepcopy(cfg)
                bad["moa"]["presets"]["default"]["reference_models"] = [entry(models[3])]
                self.assertIn("REF1(preset)", s.final_probe_gate(bad, models, False))
                bad = copy.deepcopy(cfg)
                bad["fallback_providers"].append(entry(models[4]))
                self.assertIn("FB2", s.final_probe_gate(bad, models, False))
                self.assertIsNotNone(s.final_probe_gate(cfg, models, True))
            finally:
                s.end_round()
        self.assertIsNotNone(s.final_probe_gate(cfg, models, False))  # sem rodada = sem prova

    def test_c13_begin_round_clears_all_round_state(self):
        s = self.sel
        s._PROBE_PASSED.add("x"); s._PROBE_CACHE["x"] = {"ok": True}
        s._ROUND_REJECTED_FAMILIES.add("f"); s._ROUND_DEAD_SOURCES.add("google")
        s._SOURCE_FAILS["google"] = 2; s._PROBE_REJECTIONS.append({})
        s.begin_round()
        try:
            for st in (s._PROBE_PASSED, s._PROBE_CACHE, s._ROUND_REJECTED_FAMILIES,
                       s._ROUND_DEAD_SOURCES, s._SOURCE_FAILS, s._PROBE_REJECTIONS, s._ROUND_PROBES):
                self.assertFalse(st)
            self.assertIsNotNone(s._ROUND_PROBES)
        finally:
            s.end_round()
        self.assertIsNone(s._ROUND_PROBES)

    def test_b4_alive_compares_canonical_families(self):
        s = self.sel
        s.begin_round()
        try:
            s._ROUND_REJECTED_FAMILIES.add(s.canonical_family("tencent/hy4-flash-20261116"))
            pool = [{"_model_id": "a", "_source": "nous", "_family": "tencent/hy4-flash-20261116"},
                    {"_model_id": "b", "_source": "nous", "_family": "outra/fam"}]
            self.assertEqual([m["_model_id"] for m in s._alive(pool, set())], ["b"])
        finally:
            s.end_round()


class T14V528CatalogFreshness(Base):
    """V5.2.8: o catálogo reflete o que o provedor oferece agora. Falha de rodada anterior não
    tira modelo do pool (o servidor pode só estar sobrecarregado naquele horário), e modelo que
    gera texto a partir de texto+imagem+vídeo não é descartado como "modelo de vídeo"."""

    setUp = T12V526Interactions.setUp
    models = T12V526Interactions.models
    entry = T12V526Interactions.entry
    run_live = T12V526Interactions.run_live
    assert_invariants = T12V526Interactions.assert_invariants

    def test_failures_from_previous_rounds_do_not_quarantine(self):
        dead = {f"{m['_source']}::{m['_family']}": {"fails": 9, "ema_ms": None, "last_ok": None,
                                                    "samples": 9} for m in self.models()}
        ok = lambda m, calls: {"ok": True, "http_status": 200, "latency_ms": 100}
        rc, calls, written, *_ , logs = self.run_live(
            ok, {"model": {"default": "antes", "provider": "openrouter"}}, rel=dead)
        self.assertEqual(rc, 0)
        self.assertTrue(calls, "nenhum probe: modelos com falhas antigas ficaram de fora")
        self.assertFalse([l for l in logs if "Quarentena" in l or "quarentena" in l], logs)
        catalog = json.loads((self.home / "model-selector" / "catalog.json").read_text())
        self.assertEqual(catalog["total"], len(self.models()))

    def nous(self, mid, desc, inputs, outputs):
        return self.sel.enrich({"id": mid, "context_length": 256000, "description": desc,
                                "pricing": {"prompt": "0", "completion": "0"},
                                "architecture": {"input_modalities": inputs,
                                                 "output_modalities": outputs}}, "nous")

    def test_text_output_model_with_video_input_is_eligible(self):
        m = self.nous("stepfun/step-3.7-flash:free", "Multimodal: understands images and video.",
                      ["text", "image", "video"], ["text"])
        self.assertTrue(self.sel.base_eligible(m))

    def test_declared_modalities_still_exclude_non_text_models(self):
        cases = [("acme/clip-maker:free", ["text"], ["video"]),
                 ("acme/painter:free", ["text"], ["image"]),
                 ("acme/transcriber:free", ["audio"], ["text"]),
                 ("acme/embed-large:free", ["text"], ["text"]),
                 ("acme/llama-guard-5:free", ["text"], ["text"])]
        for mid, i, o in cases:
            self.assertFalse(self.sel.base_eligible(self.nous(mid, "", i, o)), mid)

    def test_without_declared_modalities_the_terms_still_apply(self):
        m = self.sel.enrich({"id": "acme/x:free", "description": "text-to-video generation"}, "nous")
        self.assertFalse(self.sel.base_eligible(m))

    def test_not_free_keeps_every_refusal_of_the_round_and_drops_older_rounds(self):
        import time as _t
        nf = self.home / "model-selector" / "not_free.json"
        nf.write_text(json.dumps({"rodada/anterior": {"reason": "x", "ts": _t.time() - 8 * 3600}}))
        self.sel._ROUND_STARTED_AT = _t.time()
        for mid in ("gemini-4-neon", "gemini-4-carbon", "gemini-4-argon"):
            self.sel.mark_not_free({"_model_id": mid}, "google: fora do free tier (limit 0)")
        self.assertEqual(sorted(json.loads(nf.read_text())),
                         ["gemini-4-argon", "gemini-4-carbon", "gemini-4-neon"])
        self.assertEqual(self.sel._load_not_free(), {})   # rodada seguinte começa sem exclusões


CONFIG_WITH_COMMENTS = """\
# cabeçalho do usuário: não pode sumir
model:
  default: velho/main:free   # MAIN atual
  provider: openrouter
approvals:
  mode: off          # sem aspas: PyYAML lê False
display:
  skin: 'mono'
fallback_providers:
  - provider: custom
    model: '@cf/qwen/qwen3.8-27b'
  - provider: gemini
    model: gemini-3-flash-preview
moa:
  reference_models:
    - provider: gemini
      model: gemini-2.5-flash-lite
  presets:
    default:
      reference_models:
        - provider: gemini
          model: gemini-2.5-flash-lite
# rodapé do usuário
zz_ultima_chave: 1
"""


class T13V527ConfigWrite(Base):
    """V5.2.7: gravação do config preserva o documento; backup no diretório do Hermes."""

    def setUp(self):
        import yaml
        self.yaml = yaml
        self.cfg = self.sel.CONFIG_FILE
        self.cfg.write_text(CONFIG_WITH_COMMENTS, encoding="utf-8")
        os.chmod(self.cfg, 0o600)
        bdir = self.home / "backups"
        shutil.rmtree(bdir, ignore_errors=True)

    def _new_config(self):
        new = copy.deepcopy(self.sel.load_config())
        new["model"]["default"] = "novo/main:free"
        new["fallback_providers"] = [{"provider": "nvidia", "model": "nvidia/nemotron"},
                                     {"provider": "gemini", "model": "gemini-3.5-flash"}]
        refs = [{"provider": "gemini", "model": "gemini-2.5-flash-lite"},
                {"provider": "nvidia", "model": "nvidia/bolt"}]
        new["moa"]["reference_models"] = copy.deepcopy(refs)
        new["moa"]["presets"]["default"]["reference_models"] = copy.deepcopy(refs)
        return new

    def test_write_keeps_comments_order_and_untouched_lines(self):
        new = self._new_config()
        self.sel.atomic_write_yaml(self.cfg, new)
        text = self.cfg.read_text(encoding="utf-8")
        self.assertEqual(self.yaml.safe_load(text), new)
        for kept in ("# cabeçalho do usuário: não pode sumir", "# rodapé do usuário",
                     "  provider: openrouter", "  skin: 'mono'", "zz_ultima_chave: 1"):
            self.assertIn(kept, text)
        self.assertLess(text.index("approvals:"), text.index("fallback_providers:"))
        self.assertTrue(text.rstrip().endswith("zz_ultima_chave: 1"))
        self.assertEqual(stat.S_IMODE(self.cfg.stat().st_mode), 0o600)

    def test_unchanged_yaml11_boolean_is_not_rewritten(self):
        self.sel.atomic_write_yaml(self.cfg, self._new_config())
        self.assertIn("  mode: off", self.cfg.read_text(encoding="utf-8"))

    def test_removed_and_added_keys(self):
        new = self._new_config()
        del new["display"]
        new["nova_secao"] = {"chave": "yes"}       # string ambígua em YAML 1.1
        self.sel.atomic_write_yaml(self.cfg, new)
        self.assertEqual(self.yaml.safe_load(self.cfg.read_text(encoding="utf-8")), new)

    def test_without_ruamel_falls_back_to_a_correct_plain_dump(self):
        new = self._new_config()
        with unittest.mock.patch.dict(sys.modules, {"ruamel": None, "ruamel.yaml": None}):
            self.sel.atomic_write_yaml(self.cfg, new)
        self.assertEqual(self.yaml.safe_load(self.cfg.read_text(encoding="utf-8")), new)

    def test_backup_lands_in_hermes_backups_dir(self):
        before = self.cfg.read_bytes()
        backup = self.sel.backup_config()
        self.assertEqual(backup.parent, self.home / "backups" / "config")
        self.assertTrue(backup.name.startswith("config.yaml.bak."))
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(sorted(p.name for p in self.home.glob("config.yaml.bak*")), [])


class T15V5210CloudflarePaid(Base):
    """V5.2.10 fase 1: Cloudflare 403 code 5035 ("not available on the Workers Free plan")
    é modelo PAGO. Até a 5.2.9 só chamava mark_not_free() e o resultado do probe não
    levava not_free=True: _counts_as_attempt() contava como reprovação do MODELO e a rodada
    de 19/12/2026 13:41 gastou 3 das 8 tentativas de MAIN em @cf pagos (abort exit 3)."""

    BODY_5035 = ('{"errors":[{"message":"AiError: This model is not available on the '
                 'Workers Free plan","code":5035}],"success":false}')

    def probe_cf(self, status, body):
        import io
        import urllib.error
        s = self.sel
        m = next(x for x in self.pool() if x["_source"] == "cloudflare")
        saved = (s.urllib.request.urlopen, s._resolve_key, s.config_entry)

        def fake(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, status, "x", {}, io.BytesIO(body.encode()))
        s.urllib.request.urlopen = fake
        s._resolve_key = lambda _m: "test-key"
        s.config_entry = lambda _m: {"model": _m["_model_id"], "provider": "custom",
                                     "base_url": "https://x"}
        for st in (s._LAST_PROBE, s._SOURCE_FAILS, s._ROUND_DEAD_SOURCES):
            st.clear()
        try:
            ok = s.probe_ok(m)
            return m, ok, dict(s._LAST_PROBE)
        finally:
            s.urllib.request.urlopen, s._resolve_key, s.config_entry = saved

    def test_5035_sets_not_free_and_spends_no_attempt(self):
        m, ok, last = self.probe_cf(403, self.BODY_5035)
        self.assertFalse(ok)
        self.assertTrue(last.get("not_free"))
        self.assertEqual(last.get("reason"), "cloudflare: indisponível no Workers Free plan")
        self.assertFalse(self.sel._counts_as_attempt())
        self.assertIn(m["_model_id"], json.loads(self.sel.NOT_FREE_FILE.read_text()))
        self.assertEqual(self.sel._SOURCE_FAILS.get("cloudflare", 0), 0)

    def test_plain_403_still_spends_attempt(self):
        _, ok, last = self.probe_cf(403, '{"errors":[{"message":"Forbidden","code":10000}]}')
        self.assertFalse(ok)
        self.assertFalse(last.get("not_free"))
        self.assertTrue(self.sel._counts_as_attempt())


class T16V5210CloudflareRequirePaid(Base):
    """V5.2.10 fase 2: o catálogo da Cloudflare (`ai/models/search`) marca com a propriedade
    `require_workers_paid: "true"` os modelos que respondem 5035 no plano Free. Esses saem
    do pool já no fetch, sem gastar probe (19/12/2026: exatamente os 4 @cf que deram 5035)."""

    @staticmethod
    def raw(name, paid=None):
        props = [{"property_id": "context_window", "value": "131072"}]
        if paid is not None:
            props.append({"property_id": "require_workers_paid", "value": paid})
        return {"name": name, "description": "LLM", "properties": props,
                "task": {"id": "t", "name": "Text Generation", "description": "text generation"}}

    def fetch(self, models, env=None):
        import os
        from unittest import mock
        base = {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"}
        base.update(env or {})
        with mock.patch.dict(os.environ, base), \
             mock.patch.object(self.sel, "http_json", return_value={"result": models}):
            return [m["_model_id"] for m in self.sel.fetch_cloudflare()]

    def test_require_workers_paid_is_dropped_before_probe(self):
        ids = self.fetch([self.raw("@cf/zai-org/glm-5.3", "true"),
                          self.raw("@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
                          self.raw("@cf/openai/gpt-oss-120b", "false")])
        self.assertNotIn("@cf/zai-org/glm-5.3", ids)
        self.assertIn("@cf/meta/llama-3.3-70b-instruct-fp8-fast", ids)
        self.assertIn("@cf/openai/gpt-oss-120b", ids)

    def test_value_variants(self):
        for v in ("true", "True", True, "1"):
            self.assertTrue(self.sel._cf_requires_paid(self.raw("@cf/x/y", v)), v)
        for v in (None, "false", False, "", "0"):
            self.assertFalse(self.sel._cf_requires_paid(self.raw("@cf/x/y", v)), v)
        self.assertFalse(self.sel._cf_requires_paid({"name": "@cf/x/y"}))

    def test_opt_out_env_keeps_paid_models(self):
        ids = self.fetch([self.raw("@cf/zai-org/glm-5.3", "true")],
                         env={"HERMES_CF_SKIP_PAID": "0"})
        self.assertIn("@cf/zai-org/glm-5.3", ids)


class T17V5210CanonicalFamily(Base):
    """V5.2.10 fase 3: a mesma LLM com grafias diferentes entre provedores é UMA família.
    Na 5.2.9 o config de 18/12/2026 gravou nemotron-3.5-super-vl em FB2 (openrouter) e FB3
    (nvidia, sufixo -120b-a12b), e a rodada de 19/12 sondou glm-5.3 duas vezes como MAIN
    (z-ai na OpenRouter, zai-org na Cloudflare). Rotas flutuantes da OpenRouter (aliases
    '~...-latest' e o roteador 'openrouter/free') não têm LLM fixa e saem do pool."""

    SAME = [
        ("@cf/zai-org/glm-5.3", "z-ai/glm-5.3:free"),
        ("zai-org/glm-5.3", "z-ai/glm-5.3-20260816"),
        ("nvidia/nemotron-3.5-super-vl-120b-a12b", "nvidia/nemotron-3.5-super-vl:free"),
        ("nvidia/nemotron-3.5-lightning-30b-a3b", "nvidia/nemotron-3.5-lightning-20260807"),
        ("nvidia/nemotron-3-ultra-550b-a55b", "nvidia/nemotron-3-ultra-550b-a55b-20260604"),
        ("deepseek-ai/deepseek-v4.1-flash", "deepseek/deepseek-v4.1-flash:free"),
        ("minimaxai/minimax-m3.1-flash", "minimax/minimax-m3.1-flash"),
        ("stepfun-ai/step-5", "stepfun/step-5"),
        ("mistralai/mistral-large-4-1t-a52b", "mistral/mistral-large-4"),
    ]
    DIFFERENT = [
        ("z-ai/glm-5.3", "z-ai/glm-5.3-flash"),
        ("nvidia/nemotron-3.5-lightning", "nvidia/nemotron-3.5-super-vl"),
        ("google/gemma-4-26b-a4b-it", "google/gemma-4-31b-it"),
        ("recursive/flint-v1.1", "recursive/flint-v1.0"),
        ("@cf/openai/gpt-oss-120b", "@cf/openai/gpt-oss-20b"),
        ("@cf/qwen/qwen3.8-27b", "qwen/qwen3.8-235b"),
    ]

    def test_same_llm_collapses(self):
        cf = self.sel.canonical_family
        for a, b in self.SAME:
            self.assertEqual(cf(a), cf(b), (a, b))

    def test_distinct_llms_stay_distinct(self):
        cf = self.sel.canonical_family
        for a, b in self.DIFFERENT:
            self.assertNotEqual(cf(a), cf(b), (a, b))

    # --- rotas flutuantes da OpenRouter ----------------------------------------------------
    @staticmethod
    def or_raw(mid):
        return {"id": mid, "name": mid, "context_length": 262144,
                "pricing": {"prompt": "0", "completion": "0"},
                "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}}

    def fetch_or(self, ids, env=None):
        import os
        from unittest import mock
        base = {"OPENROUTER_API_KEY": "k"}
        base.update(env or {})
        with mock.patch.dict(os.environ, base), \
             mock.patch.object(self.sel, "http_json",
                               return_value={"data": [self.or_raw(i) for i in ids]}):
            return [m["_model_id"] for m in self.sel.fetch_openrouter()]

    def test_floating_routes_dropped(self):
        ids = self.fetch_or(["recursive/flint-v1.1:free", "~recursive/flint-latest:free",
                             "~z-ai/glm-latest:free", "openrouter/free", "z-ai/glm-5.3:free"])
        self.assertEqual(sorted(ids), ["recursive/flint-v1.1:free", "z-ai/glm-5.3:free"])

    def test_floating_routes_opt_in(self):
        ids = self.fetch_or(["~recursive/flint-latest:free", "openrouter/free"],
                            env={"HERMES_OR_KEEP_FLOATING": "1"})
        self.assertEqual(sorted(ids), ["openrouter/free", "~recursive/flint-latest:free"])

    # --- rota paga não derruba a família (outra rota pode ser free) -------------------------
    PAID = {"ok": False, "http_status": 403, "not_free": True,
            "reason": "cloudflare: indisponível no Workers Free plan"}
    DOWN = {"ok": False, "http_status": 503, "reason": "HTTP 503"}

    def setUp(self):
        for s in (self.sel._SOURCE_FAILS, self.sel._ROUND_DEAD_SOURCES, self.sel._LAST_PROBE,
                  self.sel._PROBE_PASSED, self.sel._ROUND_REJECTED_FAMILIES,
                  self.sel._ROUND_PAID_ROUTES):
            s.clear()

    def tearDown(self):
        self.setUp()

    @staticmethod
    def routes():
        cf = {"_model_id": "@cf/zai-org/glm-5.3", "_source": "cloudflare",
              "_family": "@cf/zai-org/glm-5.3"}
        orr = {"_model_id": "z-ai/glm-5.3:free", "_source": "openrouter",
               "_family": "z-ai/glm-5.3-20260816"}
        return cf, orr

    def probe(self, model, res):
        from unittest import mock
        with mock.patch.object(self.sel, "warmup_model", return_value=dict(res)), \
             mock.patch.object(self.sel, "record_reliability"):
            return self.sel.probe_ok(model)

    def test_paid_route_keeps_family_alive_on_other_route(self):
        cf, orr = self.routes()
        self.assertFalse(self.probe(cf, self.PAID))
        self.assertFalse(self.sel.family_rejected(self.sel.canonical_family(orr["_family"])))
        self.assertFalse(self.sel._counts_as_attempt())
        alive = [m["_model_id"] for m in self.sel._alive([cf, orr], set())]
        self.assertEqual(alive, ["z-ai/glm-5.3:free"])        # só a rota paga sai
        self.assertIsNotNone(self.sel._blocked_reason(cf, set(), set()))
        self.assertIsNone(self.sel._blocked_reason(orr, set(), set()))

    def test_real_failure_still_kills_family_on_every_route(self):
        cf, orr = self.routes()
        self.assertFalse(self.probe(orr, self.DOWN))
        self.assertEqual(self.sel._alive([cf, orr], set()), [])

    def test_begin_round_clears_paid_routes(self):
        cf, _ = self.routes()
        self.probe(cf, self.PAID)
        self.assertTrue(self.sel._ROUND_PAID_ROUTES)
        self.sel.begin_round()
        try:
            self.assertFalse(self.sel._ROUND_PAID_ROUTES)
        finally:
            self.sel.end_round()


class T18V5210NvidiaSeed(Base):
    """V5.2.10 fase 4: a seed NVIDIA guardava slugs do SITE ("z-ai/glm-5-3-flash",
    "kimi-k3_1-pro") e a API devolve IDs com ponto ("z-ai/glm-5.3-flash"); normalize() não
    converte "." e o casamento falhava. Efeito real: z-ai/glm-5.3-flash (badge Free Endpoint)
    saiu do pool após UM timeout, sem a proteção de transiente que a seed deveria dar."""

    def test_seed_key_ignores_separators(self):
        k = self.sel._nv_id_key
        self.assertEqual(k("z-ai/glm-5-3-flash"), k("z-ai/glm-5.3-flash"))
        self.assertEqual(k("moonshotai/kimi-k3_1-pro"), k("moonshotai/kimi-k3.1-pro"))
        self.assertEqual(k("perplexity-ai/pplx-decider-v1-3"), k("perplexity-ai/pplx-decider-v1.3"))
        self.assertNotEqual(k("z-ai/glm-5.3"), k("z-ai/glm-5.3-flash"))

    def discover(self, mid, status, seed):
        from unittest import mock
        with mock.patch.object(self.sel, "DEFAULT_NVIDIA_FREE_MODELS", set(seed)), \
             mock.patch.object(self.sel, "_nvidia_probe_one", return_value=status):
            if self.sel.NVIDIA_PROBE_FILE.exists():
                self.sel.NVIDIA_PROBE_FILE.unlink()
            return self.sel.nvidia_discover_free([{"id": mid}], "k")

    def test_transient_seed_member_kept_with_site_slug(self):
        free = self.discover("z-ai/glm-5.3-flash", 0, {"z-ai/glm-5-3-flash"})
        self.assertIn(self.sel.normalize("z-ai/glm-5.3-flash"), free)

    def test_transient_non_seed_dropped(self):
        free = self.discover("z-ai/glm-5.3-flash", 0, {"z-ai/glm-5.3"})
        self.assertEqual(free, set())

    def test_permanent_404_dropped_even_in_seed(self):
        free = self.discover("z-ai/glm-5.3-flash", 404, {"z-ai/glm-5.3-flash"})
        self.assertEqual(free, set())

    def test_rigid_mode_matches_dotted_api_id(self):
        import os
        from unittest import mock
        raw = [{"id": "z-ai/glm-5.3-flash"}, {"id": "acme/unknown-1"}]
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": "k", "HERMES_NVIDIA_DISCOVERY": "0"}), \
             mock.patch.object(self.sel, "DEFAULT_NVIDIA_FREE_MODELS", {"z-ai/glm-5-3-flash"}), \
             mock.patch.object(self.sel, "http_json", return_value={"data": raw}):
            ids = [m["_model_id"] for m in self.sel.fetch_nvidia()]
        self.assertEqual(ids, ["z-ai/glm-5.3-flash"])

    def test_seed_uses_api_ids(self):
        """Seed atualizada (19/12/2026): cards com badge Free Endpoint, modalidade chat e ID
        resolvido no /models. Forma da API (com ponto), sem slugs do site."""
        seed = self.sel.DEFAULT_NVIDIA_FREE_MODELS
        self.assertIn("z-ai/glm-5.3-flash", seed)
        self.assertIn("poolside/laguna-xs-2.1", seed)
        for gone in ("meta/muse-glimmer-30b", "deepseek-ai/deepseek-v4.1-flash", "z-ai/glm-5-3"):
            self.assertNotIn(gone, seed)
        for mid in seed:
            self.assertRegex(mid, r"^[a-z0-9-]+/[a-z0-9.-]+$")
            self.assertNotIn("_", mid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
