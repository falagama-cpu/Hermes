#!/usr/bin/env python3
"""audit_copies.py — auditoria SOMENTE LEITURA das cópias do free-llm-v5 numa máquina.
Compara as cópias locais (skill e <perfil>/scripts de cada perfil, clone git) com o GitHub
main de falagama-cpu/Hermes e lista o que falta publicar.

Uso:  python3 audit_copies.py [--repo CAMINHO_DO_CLONE] [--tests] [--json saida.json]
Windows: py audit_copies.py ...

Não grava nada (exceto --json), não faz commit/push, não chama provedores de LLM e nunca
imprime valores de chaves (só presente/ausente). O único efeito no clone é `git fetch`.
Atualize KNOWN com o sha256 de cada versão publicada do seletor.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import difflib
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO = "falagama-cpu/Hermes"
BRANCH = "main"
RAW = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/skills/free-llm-v5/"
FILES = [
    "SKILL.md",
    "scripts/hermes-free-model-selector-v5.py",
    "scripts/run_model_selector_v5.py",
    "scripts/install.py",
    "scripts/aa_scores.py",
    "scripts/benchlm_scores.py",
    "scripts/nvidia_official_free.py",
    "tests/test_v5_unified.py",
]
SELECTOR = "hermes-free-model-selector-v5.py"

KNOWN = {
    "685080c40e4825879254e410c195bc5402980312582d410dda92be01dbc50363":
        "GitHub main 2d69025 — V5.2.4, sem disjuntor",
    "691d02d7c8c36f32027447243df026f42b1f976343ad5ee3319edb3dff944153":
        "V5.2.4 + disjuntor, banner 5.2.3 (rascunho da V5.2.5, rk3318-box)",
    "60424d9c6a091a5a1c6e8d05bbeee0cd1e07eb66e10f196b1ef718121518294b":
        "V5.2.5 sobre 2d69025 (não publicada; sem B3)",
    "470b1f2398174312312696e73b7215bfc5303ef0578b1695d78bec357a488737":
        "GitHub main 1e93fd6 (01/12) — B3, sem disjuntor",
    "9ccec568d75c5fd8fc47a6362d074a66dee5bd6a9e784f4df9d09547a5092d2d":
        "V5.2.5 — 1e93fd6 + disjuntor por fonte",
    "33fc5cd345f5ad4d3fd5850304419225cb5d1ea22a02b8291c3f67f13d7f6022":
        "V5.2.6 — GitHub main 19dd1a0/c4e5769 (LIVE dry-run e rodada de produção em 01/12)",
    "0000f91ba3cf786cf9dc2acf96d3cc45749cdd8b42f6ef931a442961fbfa1b3a":
        "V5.2.7 — GitHub main f724e67 (gravação preserva formatação; backup em backups/config/)",
    "5d5835344e395a0e11f7772d722de408a9d4d5b597af971cf6477f5da010aa2d":
        "V5.2.8 — GitHub main 469016e (sem quarentena entre rodadas; filtro por modalidades)",
    "4ff6da765418759c73e2742494c20983d8b21c2a07f99cee1e97c4e0fe97a3b0":
        "V5.2.9 — not_free.json guarda todas as recusas da rodada (council lê o arquivo)",
    "75facdcfd92b63035d655db8d953667aae6bb1e4e7130b901d542a6c53069b9e":
        "V5.2.10 — CF 5035 não gasta tentativa, require_workers_paid, família canônica, "
        "rota paga ≠ família morta, seed NVIDIA por _nv_id_key",
}
UNKNOWN = "desconhecido — sha256 fora de KNOWN; marcadores abaixo NÃO aprovam a cópia"

# Marcadores da correção EFETIVA de cada item (não da tentativa antiga). Até a V5.2.5,
# `filter_preserved_refs` existia mas B2 continuava aberto (refs antigas gravadas sem probe),
# e `_MOA_REFS_WARNED` é a flag do B3, não do B4 — usá-los marcava B2/B4 como presentes.
FEATURES = [
    ("B1  finish_reason=length aceito c/ total_tokens>prompt", r"total_tokens > prompt_tokens"),
    ("B2  refs antigas do MoA revalidadas por probe (5.2.6)", r"def legacy_ref_candidates"),
    ("B3  warn_empty_moa_references(count)", r"def warn_empty_moa_references"),
    ("B3  aviso conta só refs aprovadas (5.2.6)", r"MOA_NO_REFS_WARNING\s*="),
    ("B4  família reprovada bloqueada em todos os caminhos (5.2.6)", r"def family_rejected"),
    ("B5  busca progressiva de fallbacks (5.2.6)", r"def select_fallbacks"),
    ("B8  Cloudflare 4006 desliga a fonte (5.2.6)", r"account_quota=True"),
    ("B10 registro único de probes da rodada (5.2.6)", r"_ROUND_PROBES"),
    ("S1  begin_round/end_round (5.2.6)", r"def begin_round"),
    ("I4  gate final antes de gravar (5.2.6)", r"def final_probe_gate"),
    ("A14 Google 429 não aprova probe", r'_source"\] == "google" and status == 429'),
    ("R1  fail-closed (SelectionAborted)", r"class SelectionAborted"),
    ("5.2.5 disjuntor por fonte", r"_ROUND_DEAD_SOURCES"),
    ("5.2.5 não-free não gasta tentativa", r"def _counts_as_attempt"),
    ("5.2.5 MOA ignora família reprovada como MAIN",
     r'final_moa\["_family"\] not in dead_families|_blocked_reason\(final_moa'),
]
BREAKER = "5.2.5 disjuntor por fonte"
KEYS = ["ARTIFICIAL_ANALYSIS_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY", "NOUS_API_KEY",
        "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "GOOGLE_API_KEY"]

report: dict = {"host": platform.node() or "?"}


def h(title: str) -> None:
    print(f"\n=== {title} " + "=" * max(0, 70 - len(title)))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read(p: Path) -> bytes | None:
    try:
        return p.read_bytes()
    except OSError:
        return None


def fetch(url: str) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "free-llm-v5-audit"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except Exception as exc:
        print(f"  ! falha ao baixar {url}: {exc}")
        return None


def run(cmd, cwd=None, timeout=60, env=None):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", env=env)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as exc:
        return -1, f"{type(exc).__name__}: {exc}"


def hermes_roots() -> list[Path]:
    roots = []
    hh = os.environ.get("HERMES_HOME", "").strip()
    if hh:
        p = Path(os.path.expandvars(os.path.expanduser(hh)))
        roots.append(p.parent.parent if p.parent.name == "profiles" else p)
    roots.append(Path.home() / ".hermes")
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", "")
        roots.append((Path(base) if base else Path.home() / "AppData" / "Local") / "hermes")
    out = []
    for r in roots:
        if r.is_dir() and r.resolve() not in [x.resolve() for x in out]:
            out.append(r)
    return out


def profiles(root: Path):
    out = [("default", root)]
    pdir = root / "profiles"
    if pdir.is_dir():
        out += [(p.name, p) for p in sorted(pdir.iterdir()) if p.is_dir()]
    return out


def find_repos(explicit):
    cands = [Path(explicit).expanduser()] if explicit else []
    home = Path.home()
    for base in [home, home / "src", home / "git", home / "repos", home / "projetos", home / "Projects",
                 home / "Documents", home / "Documentos", home / "Desktop", home / "GitHub",
                 home / "Documents" / "GitHub", home / ".hermes" / "cache" / "scratch"]:
        for name in ["Hermes", "hermes", "Hermes-skills"]:
            cands.append(base / name)
    out = []
    for c in cands:
        if (c / ".git").exists() and (c / "skills" / "free-llm-v5").is_dir():
            rp = c.resolve()
            if rp not in out:
                out.append(rp)
    return out


def analyze(text: str) -> dict:
    res = {}
    m = re.search(r'NOT_FREE_TTL_S\s*=\s*int\(os\.environ\.get\("HERMES_NOT_FREE_TTL_S",\s*"(\d+)"', text)
    res["not_free_ttl"] = m.group(1) if m else "?"
    m = re.search(r"^PROBE_MAX_ATTEMPTS\s*=\s*(\d+)", text, re.M)
    res["probe_max"] = m.group(1) if m else "?"
    m = re.search(r'^SELECTOR_VERSION\s*=\s*"([^"]+)"', text, re.M)
    res["version"] = m.group(1) if m else "?"
    res["lines"] = text.count("\n")
    res["features"] = {label: bool(re.search(rx, text)) for label, rx in FEATURES}
    return res


def identify(data: bytes) -> dict:
    """Identidade de uma cópia: SÓ o sha256 em KNOWN identifica a versão. Marcadores de
    texto indicam o que a cópia contém, mas nunca promovem uma cópia desconhecida (cópia
    editada, parcial ou de outra origem) a uma versão conhecida."""
    digest = sha(data)
    a = analyze(data.decode("utf-8", "replace"))
    a.update(sha256=digest, known=KNOWN.get(digest), identity=KNOWN.get(digest, UNKNOWN))
    return a


def show_copy(label, path, gh_sel):
    data = read(path)
    if data is None:
        return None
    a = identify(data)
    digest = a["sha256"]
    text = data.decode("utf-8", "replace")
    print(f"\n  [{label}] {path}")
    print(f"    sha256 {digest[:16]}…  {a['identity']}")
    print(f"    {a['lines']} linhas | SELECTOR_VERSION {a['version']} | PROBE_MAX_ATTEMPTS={a['probe_max']}"
          f" | NOT_FREE_TTL_S={a['not_free_ttl']}")
    for f, ok in a["features"].items():
        print(f"      {'✓' if ok else '✗'} {f}")
    if gh_sel is not None:
        if digest == sha(gh_sel):
            print("    = idêntico ao GitHub main")
        else:
            d = list(difflib.unified_diff(gh_sel.decode("utf-8", "replace").splitlines(),
                                          text.splitlines(), lineterm="", n=0))
            add = sum(1 for l in d if l.startswith("+") and not l.startswith("+++"))
            rem = sum(1 for l in d if l.startswith("-") and not l.startswith("---"))
            print(f"    ≠ difere do GitHub main: +{add} / -{rem} linhas")
            a["diff_vs_github"] = {"added": add, "removed": rem}
    a.update(path=str(path))
    return a


def env_keys(envf: Path) -> dict:
    try:
        lines = envf.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return {}
    vals = {}
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")
    return {k: bool(vals.get(k) or os.environ.get(k)) for k in KEYS}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", help="caminho do clone git de falagama-cpu/Hermes")
    ap.add_argument("--tests", action="store_true", help="roda os testes offline de cada cópia")
    ap.add_argument("--json", help="grava o relatório em JSON neste arquivo")
    args = ap.parse_args()
    print(f"free-llm-v5 audit — host {report['host']} — Python {sys.version.split()[0]} — {sys.platform}")

    h("1. GitHub main")
    gh = {f: fetch(RAW + f) for f in FILES}
    gh_sel = gh.get("scripts/" + SELECTOR)
    rc, out = run(["git", "ls-remote", f"https://github.com/{REPO}.git", f"refs/heads/{BRANCH}"], timeout=30)
    head = out.split()[0] if rc == 0 and out.strip() else "?"
    print(f"  {REPO}@{BRANCH} = {head[:7]}")
    if gh_sel:
        print(f"  seletor sha256 {sha(gh_sel)[:16]}…  {KNOWN.get(sha(gh_sel), 'desconhecido (main mudou)')}")
    report["github"] = {"head": head, "selector_sha256": sha(gh_sel) if gh_sel else None}

    h("2. Cópias locais do seletor")
    copies = []
    roots = hermes_roots()
    if not roots:
        print("  nenhum diretório do Hermes encontrado")
    for root in roots:
        for name, ph in profiles(root):
            for kind, p in [("skill", ph / "skills" / "free-llm-v5" / "scripts" / SELECTOR),
                            ("cron", ph / "scripts" / SELECTOR)]:
                a = show_copy(f"perfil {name} / {kind}", p, gh_sel)
                if a:
                    a.update(profile=name, kind=kind)
                    copies.append(a)
    repos = find_repos(args.repo)
    for r in repos:
        a = show_copy("clone git", r / "skills" / "free-llm-v5" / "scripts" / SELECTOR, gh_sel)
        if a:
            a.update(kind="repo")
            copies.append(a)
    report["copies"] = copies
    by_prof: dict = {}
    for c in copies:
        if c.get("profile"):
            by_prof.setdefault(c["profile"], {})[c["kind"]] = c["sha256"]
    for prof, d in by_prof.items():
        if "skill" in d and "cron" in d and d["skill"] != d["cron"]:
            print(f"\n  ! perfil {prof}: cópia do cron ≠ cópia da skill (cron roda versão diferente)")

    h("3. Demais arquivos da skill vs GitHub")
    bases = [(f"clone {r}", r / "skills" / "free-llm-v5") for r in repos]
    bases += [(f"skill {n}", ph / "skills" / "free-llm-v5") for root in roots for n, ph in profiles(root)
              if (ph / "skills" / "free-llm-v5").is_dir()]
    report["files"] = {}
    for label, base in bases:
        print(f"  [{label}]")
        for f in FILES:
            loc, g = read(base / f), gh.get(f)
            st = "ausente local" if loc is None else ("? (GitHub indisponível)" if g is None else
                                                    ("igual" if sha(loc) == sha(g) else "DIFERENTE"))
            if st != "igual":
                print(f"    {st:<22} {f}")
            report["files"].setdefault(label, {})[f] = st
        print("    (demais: iguais)")
        skill = read(base / "SKILL.md")
        if skill:
            t = skill.decode("utf-8", "replace")
            mv = re.search(r"^version:\s*(\S+)", t, re.M)
            print(f"    SKILL.md version: {mv.group(1) if mv else '?'}"
                  f" | menciona disjuntor: {'sim' if 'Disjuntor por fonte' in t else 'não'}")

    h("4. Git do(s) clone(s)")
    if not repos:
        print("  nenhum clone encontrado — use --repo CAMINHO")
    report["git"] = {}
    for r in repos:
        print(f"  [{r}]")
        g = {}
        for key, cmd in [("remote", ["git", "remote", "-v"]),
                         ("branch", ["git", "rev-parse", "--abbrev-ref", "HEAD"]),
                         ("head", ["git", "log", "-1", "--format=%h %cd %s", "--date=short"])]:
            g[key] = run(cmd, r)[1].strip()
        run(["git", "fetch", "-q", "origin"], r, timeout=60)
        g["ahead_behind"] = run(["git", "rev-list", "--left-right", "--count", f"origin/{BRANCH}...HEAD"], r)[1].strip()
        g["unpushed"] = run(["git", "log", "--format=%h %cd %s", "--date=short", f"origin/{BRANCH}..HEAD"], r)[1].strip()
        g["status"] = run(["git", "status", "--porcelain"], r)[1].strip()
        g["stash"] = run(["git", "stash", "list"], r)[1].strip()
        print(f"    branch {g['branch']} | HEAD {g['head']}")
        beh, ahd = (g["ahead_behind"].split() + ["?", "?"])[:2]
        print(f"    atrás do origin/{BRANCH}: {beh} | à frente (não enviados): {ahd}")
        for k, title in [("unpushed", "commits não enviados"), ("status", "mudanças não commitadas"),
                         ("stash", "stash")]:
            if g[k]:
                print(f"    {title}:")
                for line in g[k].splitlines()[:30]:
                    print(f"      {line}")
        report["git"][str(r)] = g

    h("5. Cron, execuções e chaves por perfil")
    hermes = shutil.which("hermes")
    report["profiles"] = {}
    for root in roots:
        for name, ph in profiles(root):
            sel_dir = ph / "model-selector"
            if not (sel_dir.is_dir() or (ph / "skills" / "free-llm-v5").is_dir()):
                continue
            info: dict = {}
            print(f"  [perfil {name}] {ph}")
            if hermes:
                rc, out = run([hermes, "cron", "list"], env={**os.environ, "HERMES_HOME": str(ph)}, timeout=60)
                jobs = re.findall(r"Name:\s+(\S*free[^\s]*|\S*model[^\s]*)", out)
                info["cron_jobs"] = jobs
                print(f"    cron: {', '.join(jobs) if jobs else 'nenhum job free-llm/model'}")
                if "choose-best-free-llm" in jobs:
                    print("    ! job V4 'choose-best-free-llm' ainda existe (dois escritores do config)")
            log = read(sel_dir / "last_run_v5.log")
            if log:
                t = log.decode("utf-8", "replace")
                st = (sel_dir / "last_run_v5.log").stat().st_mtime
                print(f"    last_run_v5.log ({_dt.datetime.fromtimestamp(st):%Y-%m-%d %H:%M}):")
                for line in [l for l in t.splitlines() if re.search(r"ABORT|exit|ERRO|RESULTADO|MAIN|MOA", l)][-6:]:
                    print(f"      {line[:150]}")
            hist = read(sel_dir / "history.jsonl")
            if hist:
                rows = []
                for line in hist.decode("utf-8", "replace").splitlines():
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
                last = rows[-30:]
                abort = sum(1 for r in last if "abort" in json.dumps(r).lower())
                print(f"    history.jsonl: {len(rows)} execuções; últimas {len(last)}: {abort} com 'abort'")
                info["history"] = {"runs": len(rows), "last30_aborts": abort}
            else:
                print("    history.jsonl: ausente (nenhuma seleção gravada ainda)")
            keys = env_keys(ph / ".env")
            if keys:
                print("    chaves: " + "  ".join(f"{k.replace('_API_KEY','').replace('_API_TOKEN','_TOKEN')}="
                                              f"{'ok' if v else '—'}" for k, v in keys.items()))
            info["keys_present"] = keys
            report["profiles"][name] = info

    if args.tests:
        h("6. Testes offline")
        seen = set()
        for c in copies:
            t = Path(c["path"]).parent.parent / "tests" / "test_v5_unified.py"
            if t.exists() and str(t) not in seen:
                seen.add(str(t))
                rc, out = run([sys.executable, str(t)], cwd=t.parent.parent, timeout=600,
                              env={**os.environ, "HERMES_CODEX_REFRESH": "0"})
                summ = [l for l in out.splitlines() if re.match(r"^(Ran|OK|FAILED)", l)]
                print(f"  {t}: rc={rc}  {' | '.join(summ)}")

    h("Resumo")
    gh_has = gh_sel is not None and analyze(gh_sel.decode("utf-8", "replace"))["features"][BREAKER]
    print(f"  GitHub tem disjuntor por fonte: {'sim' if gh_has else 'não'}")
    print(f"  cópias locais com disjuntor: {sum(1 for c in copies if c['features'][BREAKER])} de {len(copies)}")
    newer = [c for c in copies if c.get("diff_vs_github")]
    if newer:
        print("  cópias locais diferentes do GitHub (candidatas a publicar ou a atualizar):")
        for c in newer:
            d = c["diff_vs_github"]
            print(f"    - {c['path']}  (+{d['added']}/-{d['removed']})")
    for r, g in report.get("git", {}).items():
        if g.get("unpushed") or g.get("status"):
            print(f"  ! {r}: há trabalho não publicado (commits locais ou mudanças não commitadas)")
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n  JSON: {Path(args.json).resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
