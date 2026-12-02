#!/usr/bin/env python3
"""Testes offline das ferramentas de auditoria: audit_copies.py, critico_fallbacks.py e
validation_runner.py (sem rede, sem tocar perfis do Hermes).

    python3 tests/test_audit_tools.py

audit_copies recebe cópias REAIS do seletor como dado de entrada (V5.2.5 e o main 1e93fd6 via
`git show` do próprio clone; V5.2.6 = arquivo atual) — é uma ferramenta que audita código-fonte,
então o código das versões é a entrada do teste, não o objeto testado.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
SELECTOR = SCRIPTS / "hermes-free-model-selector-v5.py"
FIXTURE = HERE / "fixtures" / "live_20261201.json"


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"tool_{name}", SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def git_blob(rev: str) -> bytes:
    """Cópia real de uma versão antiga do seletor, tirada do histórico git. Exige o clone de
    falagama-cpu/Hermes (numa cópia instalada da skill não há histórico: rode no clone)."""
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=HERE, capture_output=True, text=True)
    repo = Path(top.stdout.strip()) if top.returncode == 0 else None
    rel = SELECTOR.relative_to(repo).as_posix() if repo and SELECTOR.is_relative_to(repo) else None
    got = subprocess.run(["git", "show", f"{rev}:{rel}"], cwd=repo, capture_output=True) if rel else None
    if not got or got.returncode != 0:
        raise AssertionError(f"histórico git indisponível para {rev}: estes testes rodam no clone de "
                             f"falagama-cpu/Hermes, não numa cópia instalada da skill")
    return got.stdout


AC = load("audit_copies")
CRIT = load("critico_fallbacks")
VR = load("validation_runner")


class AuditCopies(unittest.TestCase):
    def feat(self, a, prefix):
        return [v for k, v in a["features"].items() if k.startswith(prefix)]

    def test_known_versions_are_identified_by_sha(self):
        cur = AC.identify(SELECTOR.read_bytes())
        self.assertIsNotNone(cur["known"], "sha do seletor atual fora de KNOWN")
        banner = re.search(rb'^SELECTOR_VERSION = "([^"]+)"', SELECTOR.read_bytes(), re.M).group(1).decode()
        self.assertIn(banner, cur["identity"])           # rótulo de KNOWN = banner do próprio seletor
        self.assertIn("V5.2.6", AC.identify(git_blob("c4e5769"))["identity"])
        self.assertIn("V5.2.5", AC.identify(git_blob("640d7fc"))["identity"])
        self.assertIn("1e93fd6", AC.identify(git_blob("1e93fd6"))["identity"])

    def test_markers_reflect_the_effective_fix_not_the_old_attempt(self):
        old = AC.identify(git_blob("640d7fc"))       # B2 e B4 ainda abertos na 5.2.5
        self.assertEqual(self.feat(old, "B2"), [False])
        self.assertEqual(self.feat(old, "B4"), [False])
        self.assertTrue(old["features"][AC.BREAKER])
        cur = AC.identify(SELECTOR.read_bytes())
        for item in ("B2", "B4", "B5", "B8", "B10", "S1", "I4"):
            self.assertEqual(self.feat(cur, item), [True], item)
        self.assertTrue(cur["features"]["5.2.5 MOA ignora família reprovada como MAIN"])

    def test_modified_copy_is_unknown_even_with_every_marker(self):
        a = AC.identify(SELECTOR.read_bytes() + b"\n# editado localmente\n")
        self.assertIsNone(a["known"])
        self.assertEqual(a["identity"], AC.UNKNOWN)
        self.assertEqual(a["features"], AC.identify(SELECTOR.read_bytes())["features"])

    def test_partial_copy_is_unknown_and_shows_missing_parts(self):
        text = SELECTOR.read_text(encoding="utf-8")
        a = AC.identify(text[: text.index("def final_probe_gate")].encode())
        self.assertEqual(a["identity"], AC.UNKNOWN)
        self.assertFalse(a["features"]["I4  gate final antes de gravar (5.2.6)"])

    def test_foreign_file_is_unknown_with_no_markers(self):
        a = AC.identify(b"print('outro programa')\n")
        self.assertEqual(a["identity"], AC.UNKNOWN)
        self.assertFalse(any(a["features"].values()))
        self.assertEqual(a["version"], "?")


class CriticoFallbacks(unittest.TestCase):
    def mutant(self, old: str, new: str) -> Path:
        work = Path(tempfile.mkdtemp(prefix="crit_mut_"))
        self.addCleanup(shutil.rmtree, work, True)
        shutil.copytree(SCRIPTS, work / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        text = SELECTOR.read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1, "mutação desatualizada")
        (work / "scripts" / SELECTOR.name).write_text(text.replace(old, new), encoding="utf-8")
        return work / "scripts"

    def test_current_selector_aborts_without_touching_state(self):
        res = CRIT.run(SCRIPTS, FIXTURE, None)
        self.assertEqual(res["veredito"], "PASS", res["criterios"])
        self.assertEqual(res["rc"], 3)
        self.assertEqual(res["arquivos_alterados"], [])
        self.assertEqual(res["efeitos_colaterais"], [])

    def test_detects_a_selector_that_writes_without_fallbacks(self):
        scripts = self.mutant("        if FALLBACK_COUNT > 0 and not final_fallbacks:\n",
                              "        if False:\n")
        res = CRIT.run(scripts, FIXTURE, None)
        self.assertEqual(res["veredito"], "FAIL")
        self.assertFalse(res["criterios"]["exit_3"] and res["criterios"]["estado_intacto"])

    def test_restores_process_globals(self):
        before = (socket.socket.connect, subprocess.run, os.kill, dict(os.environ))
        CRIT.run(SCRIPTS, FIXTURE, None)
        self.assertEqual((socket.socket.connect, subprocess.run, os.kill, dict(os.environ)), before)


class Runner(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vr_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "a.txt").write_text("1")
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(g + ["add", "."], cwd=self.repo, check=True)
        subprocess.run(g + ["commit", "-qm", "x"], cwd=self.repo, check=True)
        self.calls = {}
        self.outcome = {}

    def fn(self, cid):
        def _f(r):
            self.calls[cid] = self.calls.get(cid, 0) + 1
            st = self.outcome.get(cid, VR.PASS)
            if st == "crash":
                raise KeyboardInterrupt
            return VR.Result(st, f"{cid} {st}",
                             findings=[{"tool": "t", "test": cid, "file": "a.txt", "cause": "c"}]
                             if st == VR.FAIL else [])
        return _f

    def runner(self, extra=()):
        checks = [VR.Check("one", "offline", "1", self.fn("one"), ["a.txt"]),
                  VR.Check("two", "static", "2", self.fn("two"), ["a.txt"], ["one"]),
                  *extra]
        return VR.Runner(self.repo, self.tmp / "state", checks)

    def test_reuses_unchanged_and_reruns_when_input_changes(self):
        self.assertEqual(self.runner().execute()["final"], VR.PASS)
        r = self.runner()
        r.execute()
        self.assertEqual(self.calls, {"one": 1, "two": 1})
        self.assertTrue(r.results["one"]["reused"])
        (self.repo / "a.txt").write_text("2")
        self.runner().execute()
        self.assertEqual(self.calls, {"one": 2, "two": 2})

    def test_tampered_evidence_is_not_reused(self):
        self.runner().execute()
        ev = Path(json.loads((self.tmp / "state" / "manifest.json").read_text())["checks"]["one"]["evidence"])
        ev.write_text("adulterado")
        self.runner().execute()
        self.assertEqual(self.calls["one"], 2)

    def test_live_and_publish_are_always_blocked(self):
        live = VR.Check("live", "live", "L", lambda r: VR.Result(VR.PASS, "nunca"))
        pub = VR.Check("push", "publish", "P", lambda r: VR.Result(VR.PASS, "nunca"))
        prog = self.runner([live, pub]).execute()
        r = self.runner([live, pub])
        r.execute()
        self.assertEqual({r.results["live"]["state"], r.results["push"]["state"]}, {VR.BLOCKED})
        self.assertEqual(prog["final"], "OFFLINE_VALIDATED_LIVE_PENDING")

    def test_live_is_skipped_only_with_verified_evidence(self):
        live = VR.Check("live", "live", "L", lambda r: VR.Result(VR.PASS, "nunca"))
        pub = VR.Check("push", "publish", "P")
        self.outcome["live.evidence"] = VR.FAIL
        ev = VR.Check("live.evidence", "static", "E", self.fn("live.evidence"), volatile=True)
        r = self.runner([ev, live, pub])
        self.assertEqual(r.execute()["final"], VR.FAIL)
        self.assertEqual(r.results["live"]["state"], VR.BLOCKED)
        self.outcome["live.evidence"] = VR.PASS
        r = self.runner([ev, live, pub])
        prog = r.execute()
        self.assertEqual(r.results["live"]["state"], VR.SKIPPED)      # nunca PASS
        self.assertEqual(r.results["push"]["state"], VR.BLOCKED)
        self.assertEqual(prog["final"], "VALIDATED_PENDING_AUTHORIZATION")

    def test_all_external_steps_with_evidence_end_deployed_never_pass(self):
        steps = [VR.Check("live", "live", "L"), VR.Check("install", "operational", "I"),
                 VR.Check("push", "publish", "P")]
        evs = []
        for ev_id in ("live.evidence", "install.evidence", "publish.evidence"):
            self.outcome[ev_id] = VR.PASS
            evs.append(VR.Check(ev_id, "static", ev_id, self.fn(ev_id), volatile=True))
        r = self.runner(evs + steps)
        prog = r.execute()
        for cid in ("live", "install", "push"):
            self.assertEqual(r.results[cid]["state"], VR.SKIPPED)
        self.assertEqual(prog["final"], "VALIDATED_DEPLOYED")
        self.outcome["install.evidence"] = VR.BLOCKED          # outra versão instalada
        r = self.runner(evs + steps)
        self.assertEqual(r.execute()["final"], "VALIDATED_PENDING_AUTHORIZATION")
        self.assertEqual(r.results["install"]["state"], VR.BLOCKED)

    def test_finding_is_fixed_then_reopened_with_the_same_id(self):
        self.outcome["one"] = VR.FAIL
        r = self.runner()
        self.assertEqual(r.execute()["final"], VR.FAIL)
        self.assertEqual(r.results["two"]["state"], VR.BLOCKED)     # dependência reprovada
        (fid,) = r.state["findings"]
        self.outcome["one"] = VR.PASS
        r = self.runner()
        r.execute()
        self.assertEqual(r.results["one"]["state"], VR.FIXED)
        self.assertEqual(r.state["findings"][fid]["status"], "fixed")
        (self.repo / "a.txt").write_text("3")                       # força reexecução
        self.outcome["one"] = VR.FAIL
        r = self.runner()
        r.execute()
        self.assertEqual(list(r.state["findings"]), [fid])
        self.assertEqual(r.state["findings"][fid]["status"], "open")
        self.assertIn("reopened", [h["event"] for h in r.state["findings"][fid]["history"]])

    def test_failure_is_blocked_after_the_cycle_limit(self):
        self.outcome["one"] = VR.FAIL
        for _ in range(VR.MAX_ATTEMPTS):
            r = self.runner()
            r.execute()
        (f,) = r.state["findings"].values()
        self.assertEqual(f["status"], "blocked")

    def test_interrupted_run_is_resumed(self):
        self.outcome["two"] = "crash"
        with self.assertRaises(KeyboardInterrupt):
            self.runner().execute()
        self.outcome["two"] = VR.PASS
        r = self.runner()
        prog = r.execute()
        self.assertTrue(prog["resumed"])
        self.assertEqual(self.calls["one"], 1)
        self.assertEqual(len(list((self.tmp / "state" / "runs").iterdir())), 1)

    def test_sandbox_blocks_network_and_records_the_attempt(self):
        sb = VR.Sandbox(self.tmp / "sb")
        rc, out = sb.run([sys.executable, "-c",
                          "import socket; socket.create_connection(('example.com', 443), timeout=2)"],
                         self.tmp)
        self.assertNotEqual(rc, 0)
        self.assertIn("rede bloqueada", out)
        self.assertTrue(sb.net_attempts())
        env = sb.env()
        self.assertFalse([k for k in env if k.endswith("_API_KEY") or k.startswith("HERMES_HOME")])

    def test_unittest_summary_parser(self):
        out = ("test_a (__main__.C.test_a) ... ok\n"
               "test_b (__main__.C.test_b)\nDoc. ... expected failure\n"
               "FAIL: test_c (__main__.C.test_c)\n"
               "test_d (__main__.C.test_d)\nDoc. ... /x.py:1: ResourceWarning: unclosed\n  f()\nok\n"
               "Ran 4 tests in 0.1s\n\nFAILED (failures=1, expected failures=1)\n")
        res = VR.parse_unittest(out)
        self.assertEqual((res["ran"], res["ok"], res["failures"], res["expected_failures"]), (4, False, 1, 1))
        self.assertEqual([n for n, _ in res["expected_failure_tests"]], ["test_b"])
        self.assertEqual([n for n, _ in res["not_passing"]], ["test_c"])
        self.assertEqual([n for n, _ in res["passed"]], ["test_a", "test_d"])   # aviso intercalado

    def test_production_path_patterns(self):
        hit = lambda s: any(__import__("re").search(rx, s) for rx in VR.PROD_PATTERNS)
        for doc in ("HERMES_HOME=~/.hermes/profiles/<perfil> python3 x.py", "Path.home() / '.hermes'"):
            self.assertFalse(hit(doc), doc)
        # Montados em tempo de execução: o próprio env.paths varre este arquivo.
        for prod in ("/".join(["", "home", "fabio", "x"]), "~/.hermes/profiles/" + "pesquisa/config.yaml",
                     'Path.home() / ".hermes" / "profiles"' + ' / "pesquisa"'):
            self.assertTrue(hit(prod), prod)


if __name__ == "__main__":
    unittest.main(verbosity=2)
