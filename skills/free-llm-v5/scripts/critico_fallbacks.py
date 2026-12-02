#!/usr/bin/env python3
"""Teste crítico OFFLINE de um seletor free-llm-v5: MAIN e MOA aprovados, todo o resto reprovado.

Execução real do seletor (sem --dry-run, com --cron-mode) num HOME descartável:
  - esperado: exit 3, estado do HOME byte a byte igual (config.yaml, backups, state.json,
    history.jsonl, reliability.json; catalog.json/.yaml e *.log são artefatos de auditoria
    gravados antes da seleção, por desenho), nenhum subprocesso,
    nenhum os.kill, nenhuma conexão de rede, nenhuma rota sondada duas vezes;
  - a camada HTTP (`warmup_model`) é substituída — o `probe_ok` REAL do seletor roda
    (registro da rodada, disjuntor, contagem de tentativas, gate final);
  - pool e notas vêm do fixture (padrão: tests/fixtures/live_20261201.json, rodada LIVE de
    01/12/2026 saneada); nada é lido de perfis do Hermes.

Uso:  critico_fallbacks.py [--scripts DIR] [--fixture JSON] [--config YAML]
Saída: JSON com os critérios; exit 0 = PASS, 1 = FAIL, 2 = uso.

Histórico: substitui `live-v5.2.3-github-20261201-2000/critico_fallbacks.py`, que (1) copiava
config/caches do perfil de produção, (2) apagava com rmtree o caminho recebido em argv,
(3) trocava `probe_ok` inteiro por um falso (pulava o código sob teste a partir da V5.2.6),
(4) dependia de um cache AA < 24h do perfil (sem ele saía 4, não 3) e (5) documentava 2
argumentos mas lia 3.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
OK = {"ok": True, "http_status": 200, "latency_ms": 100}
DOWN = {"ok": False, "http_status": 503, "reason": "HTTP 503 (crítico: reprovado)"}
SECRET_PREFIXES = ("HERMES_", "OPENROUTER_", "NOUS_", "CLOUDFLARE_", "NVIDIA_", "GOOGLE_",
                   "GEMINI_", "ARTIFICIAL_", "OPENAI_", "CODEX_")


def default_config(models: list) -> dict:
    """Config com todos os blocos que o seletor reescreve, incluindo refs e fallback legado,
    para que um abort mal feito apareça como arquivo alterado."""
    def e(m):
        return {"provider": m["_provider"], "model": m["_model_id"], "base_url": "x"}
    a, b, c = models[-1], models[-2], models[-3]
    return {"model": {"default": "modelo-anterior", "provider": "anterior"},
            "moa": {"aggregator": e(a), "reference_models": [e(b)],
                    "presets": {"default": {"aggregator": e(a), "reference_models": [e(b)]}}},
            "fallback_providers": [e(c)]}


def run(scripts: Path, fixture: Path, config_text: str | None) -> dict:
    data = json.loads(fixture.read_text(encoding="utf-8"))
    models = data["models"] if isinstance(data, dict) else data
    home = Path(tempfile.mkdtemp(prefix="critico_fallbacks_"))
    side: list = []
    saved_env = dict(os.environ)
    saved = {"connect": socket.socket.connect, "cc": socket.create_connection,
             "gai": socket.getaddrinfo, "urlopen": urllib.request.urlopen, "kill": os.kill,
             **{n: getattr(subprocess, n) for n in ("run", "Popen", "call", "check_call",
                                                     "check_output")}}

    def blocked(kind):
        def _f(*a, **k):
            side.append((kind, str(a[0])[:80] if a else "?"))
            raise OSError(f"{kind} bloqueado no teste crítico")
        return _f
    try:
        (home / "model-selector").mkdir()
        import yaml
        cfg_text = config_text or yaml.safe_dump(default_config(models), allow_unicode=True,
                                                 sort_keys=False)
        (home / "config.yaml").write_text(cfg_text, encoding="utf-8")
        for k in list(os.environ):
            if k.startswith(SECRET_PREFIXES) or k.endswith("_BASE_URL"):
                del os.environ[k]
        os.environ.update(HERMES_HOME=str(home), HERMES_CODEX_REFRESH="0",
                          HERMES_GATEWAY_RESTART="0", CODEX_HOME=str(home / "no-codex"))
        socket.socket.connect = blocked("socket.connect")
        socket.create_connection = blocked("socket.create_connection")
        socket.getaddrinfo = blocked("dns")
        urllib.request.urlopen = blocked("urlopen")
        for n in ("run", "Popen", "call", "check_call", "check_output"):
            setattr(subprocess, n, blocked(f"subprocess.{n}"))
        os.kill = blocked("os.kill")

        name = f"sel_critico_{os.getpid()}"
        spec = importlib.util.spec_from_file_location(name, scripts / "hermes-free-model-selector-v5.py")
        assert spec is not None and spec.loader is not None
        s = importlib.util.module_from_spec(spec)
        sys.modules[name] = s
        sys.path.insert(0, str(scripts))
        try:
            spec.loader.exec_module(s)
        finally:
            sys.path.remove(str(scripts))
        if Path(s.HERMES_HOME).resolve() != home.resolve():
            raise SystemExit(f"HERMES_HOME do seletor não é o descartável: {s.HERMES_HOME}")

        probes: list = []

        def fake_warmup(label, model, timeout_s=15, **kw):
            if label != "probe":
                return dict(OK)
            ok = sum(1 for _, _, p in probes if p) < 2   # 1º aprovado = MAIN, 2º = MOA
            probes.append((model["_source"], model["_model_id"], ok))
            return dict(OK if ok else DOWN)

        s.collect_models = lambda: copy.deepcopy(models)
        s.warmup_model = fake_warmup
        s._load_not_free = lambda: {}
        s.load_reliability = lambda: {}
        aa = dict(data.get("aa_status") or {}, total=len(models))
        blm = dict(data.get("benchlm_status") or {})
        s.aa_scores.annotate = lambda *a, **k: dict(aa)
        s.benchlm_scores.annotate = lambda *a, **k: dict(blm)

        def snap():
            return {str(p.relative_to(home)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted(home.rglob("*")) if p.is_file()}
        before = snap()
        sys_argv = sys.argv
        sys.argv = ["selector", "--force", "--cron-mode"]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                try:
                    rc = s.main()
                except SystemExit as exc:
                    rc = exc.code
        finally:
            sys.argv = sys_argv
        after = snap()
        # catalog.json/catalog.yaml são gravados ANTES da seleção por desenho (write_catalog:
        # "fonte de auditoria") e selector.log é log; o contrato do abort é sobre o ESTADO:
        # config.yaml, backups, state.json, history.jsonl, reliability.json etc.
        audit_artifacts = {"model-selector/catalog.json", "model-selector/catalog.yaml"}
        diff = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
        changed = [k for k in diff if k not in audit_artifacts and not k.endswith(".log")]
        artifacts = [k for k in diff if k not in changed]
        routes = [(src, mid) for src, mid, _ in probes]
        version = getattr(s, "SELECTOR_VERSION", "?")
    finally:
        socket.socket.connect, socket.create_connection = saved["connect"], saved["cc"]
        socket.getaddrinfo, urllib.request.urlopen, os.kill = saved["gai"], saved["urlopen"], saved["kill"]
        for n in ("run", "Popen", "call", "check_call", "check_output"):
            setattr(subprocess, n, saved[n])
        os.environ.clear()
        os.environ.update(saved_env)
        shutil.rmtree(home, ignore_errors=True)   # só o diretório criado por este processo

    criteria = {
        "exit_3": rc == 3,
        "estado_intacto": not changed,
        "sem_efeitos_colaterais": not side,
        "main_e_moa_aprovados": sum(1 for _, _, p in probes if p) == 2,
        "fallbacks_procurados_alem_da_1a_leva": len(probes) - 2 > 3,
        "nenhuma_rota_sondada_2x": len(routes) == len(set(routes)),
    }
    return {"selector_version": version, "rc": rc, "probes": len(probes),
            "aprovados": [p[:2] for p in probes if p[2]], "reprovados": len(probes) - 2,
            "arquivos_alterados": changed, "artefatos_de_auditoria_gravados": artifacts,
            "efeitos_colaterais": side,
            "abort_msg": [l for l in buf.getvalue().splitlines() if "ABORTADA" in l][:2],
            "criterios": criteria, "veredito": "PASS" if all(criteria.values()) else "FAIL"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scripts", type=Path, default=SKILL / "scripts")
    ap.add_argument("--fixture", type=Path, default=SKILL / "tests" / "fixtures" / "live_20261201.json")
    ap.add_argument("--config", type=Path, help="config.yaml de partida (lido, nunca escrito)")
    args = ap.parse_args(argv)
    if not (args.scripts / "hermes-free-model-selector-v5.py").is_file() or not args.fixture.is_file():
        print("seletor ou fixture não encontrado", file=sys.stderr)
        return 2
    cfg = args.config.read_text(encoding="utf-8") if args.config else None
    res = run(args.scripts.resolve(), args.fixture.resolve(), cfg)
    print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    return 0 if res["veredito"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
