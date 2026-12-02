#!/usr/bin/env python3
"""validation_runner.py — auditoria e validação contínua OFFLINE do free-llm-v5.

Executa um conjunto fixo de verificações (ambiente, seletor, ferramentas, testes, documentação,
produção intocada) sobre um clone git, guarda evidência por execução e REUTILIZA uma
verificação aprovada só quando as entradas, os parâmetros, as dependências e o próprio runner
não mudaram e a evidência anterior continua íntegra. Não corrige código: registra falhas com
identificador estável (abre, reabre, marca FIXED quando a verificação ligada volta a passar,
BLOCKED após 5 ciclos sem solução) para que a correção seja feita e demonstrada.

Categorias: static e offline são executadas; operational, live e publish são SEMPRE BLOCKED
(exigem autorização explícita — nunca viram PASS). Subprocessos rodam numa sandbox: ambiente
sem credenciais, HOME e TMPDIR descartáveis dentro do --state-dir e rede bloqueada por um
sitecustomize (socket/DNS), com registro de cada tentativa.

Uso:
  validation_runner.py --state-dir DIR [--repo CLONE] [--base fa369f7] [--branch fix/v5.2.6]
                       [--only ID ...] [--force] [--import-findings JSON] [--list]
Saída: DIR/runs/<id>/ (logs + progress.json), DIR/manifest.json (última execução concluída),
DIR/state.json (histórico + falhas), DIR/FINAL_REPORT.md (consolidado, regenerado).
Estado final: PASS; VALIDATED_DEPLOYED (LIVE/instalação/publicação feitas fora do runner e
conferidas por evidência); VALIDATED_PENDING_AUTHORIZATION (só instalação/publicação aguardam);
OFFLINE_VALIDATED_LIVE_PENDING (falta LIVE); BLOCKED; FAIL. Exit 1 em FAIL/BLOCKED.
--live-evidence DIR: confere (só leitura) a evidência de uma rodada LIVE feita com autorização
fora do runner; com ela aprovada a etapa LIVE fica SKIPPED com justificativa, nunca PASS.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import hashlib
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

PASS, FAIL, FIXED, BLOCKED, SKIPPED = "PASS", "FAIL", "FIXED", "BLOCKED", "SKIPPED"
RUNNABLE = {"static", "offline"}
# Etapas que o runner nunca executa; com a evidência aprovada ficam SKIPPED (justificado), nunca PASS.
EVIDENCE_FOR = {"live": "live.evidence", "operational": "install.evidence", "publish": "publish.evidence"}
MAX_ATTEMPTS = 5
SKILL_REL = "skills/free-llm-v5"
SELECTOR_REL = f"{SKILL_REL}/scripts/hermes-free-model-selector-v5.py"
SECRET_PREFIXES = ("HERMES_", "OPENROUTER_", "NOUS_", "CLOUDFLARE_", "NVIDIA_", "GOOGLE_", "GEMINI_",
                   "ARTIFICIAL_", "OPENAI_", "CODEX_", "ANTHROPIC_", "XAI_", "GROQ_", "EXA_",
                   "FIRECRAWL_", "TELEGRAM_")
SANDBOX_SITE = '''
import os, socket
_LOG = os.environ.get("VALIDATION_NET_LOG")
def _deny(kind, target):
    if _LOG:
        with open(_LOG, "a", encoding="utf-8") as f:
            f.write(f"{os.getpid()} {kind} {str(target)[:120]}\\n")
    raise OSError(f"rede bloqueada pela sandbox de validação ({kind})")
_connect = socket.socket.connect
def _guard_connect(self, address):
    if self.family == getattr(socket, "AF_UNIX", None):
        return _connect(self, address)
    _deny("connect", address)
socket.socket.connect = _guard_connect
socket.socket.connect_ex = lambda self, address: _deny("connect_ex", address)
_gai = socket.getaddrinfo
def _guard_gai(host, *a, **k):
    if host in (None, "localhost", "127.0.0.1", "::1"):
        return _gai(host, *a, **k)
    _deny("dns", host)
socket.getaddrinfo = _guard_gai
'''


def now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha_file(p: Path) -> Optional[str]:
    try:
        return sha_bytes(p.read_bytes())
    except OSError:
        return None


def stable_id(*parts: str) -> str:
    return "F-" + hashlib.sha1("|".join(parts).encode()).hexdigest()[:10]


@dataclass
class Result:
    state: str
    summary: str
    data: dict = field(default_factory=dict)
    findings: List[dict] = field(default_factory=list)   # {tool,test,file,function,cause}
    log: str = ""


@dataclass
class Check:
    id: str
    category: str                    # static | offline | operational | live | publish
    title: str
    fn: Optional[Callable[["Runner"], Result]] = None
    inputs: List[str] = field(default_factory=list)   # globs relativos ao repo
    deps: List[str] = field(default_factory=list)
    params: dict = field(default_factory=dict)
    volatile: bool = False           # sempre reexecutar (estado externo: git, produção)
    blocked_reason: str = ""


# --------------------------------------------------------------------------- sandbox
class Sandbox:
    def __init__(self, root: Path):
        self.root = root
        self.site = root / "site"
        self.home = root / "home"
        self.tmp = root / "tmp"
        self.netlog = root / "net_attempts.log"
        for d in (self.site, self.home, self.tmp):
            d.mkdir(parents=True, exist_ok=True)
        (self.site / "sitecustomize.py").write_text(SANDBOX_SITE, encoding="utf-8")

    def env(self) -> dict:
        keep = {k: v for k, v in os.environ.items()
                if not (k.startswith(SECRET_PREFIXES) or k.endswith(("_API_KEY", "_TOKEN", "_BASE_URL"))
                        or k in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"))}
        keep.update(HOME=str(self.home), TMPDIR=str(self.tmp), TEMP=str(self.tmp), TMP=str(self.tmp),
                    PYTHONPATH=str(self.site), PYTHONDONTWRITEBYTECODE="1", TZ="UTC",
                    LANG="C.UTF-8", VALIDATION_NET_LOG=str(self.netlog), HERMES_CODEX_REFRESH="0",
                    HERMES_GATEWAY_RESTART="0")
        return keep

    def run(self, cmd: List[str], cwd: Path, timeout: int = 900, extra_env: Optional[dict] = None):
        """Executa e devolve (rc, saída); as tentativas de rede DESTA chamada ficam em net_attempts()."""
        self.netlog.write_text("", encoding="utf-8")
        env = self.env()
        env.update(extra_env or {})
        try:
            p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True,
                               timeout=timeout, encoding="utf-8", errors="replace")
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired as exc:
            return 124, f"TIMEOUT {timeout}s\n{exc.stdout or ''}{exc.stderr or ''}"

    def net_attempts(self) -> List[str]:
        try:
            return self.netlog.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout.strip()


def parse_unittest(out: str) -> dict:
    """Resumo da saída verbosa do unittest (Python 3.11+: `nome (modulo.Classe.nome)`)."""
    head = r"^(\S+) \(([\w.]+)\)(?:\n[^\n]*?)?\s*\.\.\. "
    tail = [l for l in out.splitlines() if re.match(r"^(OK|FAILED)\b", l)]
    last = tail[-1] if tail else ""
    ran = re.search(r"^Ran (\d+) tests?", out, re.M)
    res = {"ran": int(ran.group(1)) if ran else None, "ok": last.startswith("OK"),
           "expected_failure_tests": re.findall(head + r"expected failure$", out, re.M),
           "not_passing": re.findall(r"^(?:FAIL|ERROR): (\S+) \(([\w.]+)\)", out, re.M)}
    # Aprovados = todos os testes anunciados menos os que não passaram e os expected failure.
    # (Avisos em stderr podem se intercalar entre o nome e o "... ok", então não se casa o "ok".)
    seen = dict.fromkeys(re.findall(r"^(test\w*) \(([\w.]+)\)", out, re.M))
    other = set(res["not_passing"]) | set(res["expected_failure_tests"])
    res["passed"] = [t for t in seen if t not in other]
    for k, rx in (("failures", r"failures=(\d+)"), ("errors", r"errors=(\d+)"),
                  ("expected_failures", r"expected failures=(\d+)"), ("skipped", r"skipped=(\d+)")):
        m = re.search(rx, last)
        res[k] = int(m.group(1)) if m else 0
    return res


# --------------------------------------------------------------------------- runner
class Runner:
    def __init__(self, repo: Path, state_dir: Path, checks: List[Check], base: str = "",
                 branch: str = "", python: str = sys.executable):
        self.repo, self.state_dir = repo.resolve(), state_dir.resolve()
        self.checks = {c.id: c for c in checks}
        self.order = [c.id for c in checks]
        self.base, self.branch, self.python = base, branch, python
        self.live_dir: Optional[Path] = None
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.state_dir / "state.json"
        self.manifest_path = self.state_dir / "manifest.json"
        self.state = self._load(self.state_path, {"runs": [], "findings": {}})
        self.manifest = self._load(self.manifest_path, {"checks": {}})
        self.self_sha = sha_file(Path(__file__)) or "?"
        self.results: Dict[str, dict] = {}
        self.run_id = ""
        self.run_dir = self.state_dir
        self._sandbox: Optional[Sandbox] = None
        self.ctx: dict = {}

    @property
    def sandbox(self) -> Sandbox:
        if self._sandbox is None:
            self._sandbox = Sandbox(self.run_dir / "sandbox")
        return self._sandbox

    @staticmethod
    def _load(p: Path, default):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def _save(self, p: Path, data) -> None:
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True, default=str),
                       encoding="utf-8")
        os.replace(tmp, p)

    # -- fingerprints
    def input_hashes(self, check: Check) -> Dict[str, str]:
        files = sorted({str(p.relative_to(self.repo)) for g in check.inputs
                        for p in self.repo.glob(g) if p.is_file() and "__pycache__" not in p.parts})
        return {f: sha_file(self.repo / f) or "?" for f in files}

    def fingerprint(self, check: Check) -> str:
        deps = {d: self.results.get(d, {}).get("fingerprint", "?") for d in check.deps}
        blob = json.dumps({"id": check.id, "runner": self.self_sha, "params": check.params,
                           "inputs": self.input_hashes(check), "deps": deps,
                           "category": check.category}, sort_keys=True)
        return sha_bytes(blob.encode())

    def reusable(self, check: Check, fp: str) -> Optional[dict]:
        prev = self.manifest.get("checks", {}).get(check.id)
        if not prev or check.volatile or prev.get("fingerprint") != fp:
            return None
        if prev.get("state") not in (PASS, FIXED, SKIPPED):
            return None
        ev = Path(prev.get("evidence", ""))
        if not ev.is_file() or sha_file(ev) != prev.get("evidence_sha256"):
            return None
        return prev

    # -- findings
    def _finding_keys(self, check: Check, res: Result) -> List[str]:
        ids = []
        for f in res.findings:
            fid = stable_id(f.get("tool", check.id), f.get("test", ""), f.get("file", ""), f.get("cause", ""))
            ids.append(fid)
            cur = self.state["findings"].get(fid)
            if cur is None:
                cur = {"id": fid, "check": check.id, "status": "open", "attempts": 0, "history": [],
                       **{k: f.get(k, "") for k in ("tool", "test", "file", "function", "cause")}}
                self.state["findings"][fid] = cur
            elif cur["status"] in ("fixed",):
                cur["status"] = "open"
                cur["history"].append({"run": self.run_id, "event": "reopened"})
            cur["attempts"] += 1
            cur["last_evidence"] = str(self.run_dir / f"{check.id}.log")
            cur["history"].append({"run": self.run_id, "event": "fail", "summary": res.summary[:300]})
            if cur["attempts"] >= MAX_ATTEMPTS and cur["status"] == "open":
                cur["status"] = "blocked"
                cur["history"].append({"run": self.run_id, "event": f"blocked após {MAX_ATTEMPTS} ciclos"})
        return ids

    def _resolve_findings(self, check_id: str) -> List[str]:
        fixed = []
        for f in self.state["findings"].values():
            if f.get("check") == check_id and f["status"] in ("open", "blocked"):
                f["status"] = "fixed"
                f["validated_by"] = {"run": self.run_id, "check": check_id}
                f["history"].append({"run": self.run_id, "event": "fixed (verificação ligada aprovada)"})
                fixed.append(f["id"])
        return fixed

    def import_findings(self, path: Path) -> int:
        items = json.loads(path.read_text(encoding="utf-8"))
        for f in items:
            fid = f.get("id") or stable_id(f["tool"], f.get("test", ""), f.get("file", ""), f["cause"])
            cur = self.state["findings"].get(fid, {})
            merged = {**cur, **{k: v for k, v in f.items() if k != "history"}}
            merged["history"] = list(cur.get("history", [])) + [
                {"run": "import", "event": f"importado/anotado ({path.name})"}]
            merged["id"] = fid
            merged.setdefault("attempts", 1)
            self.state["findings"][fid] = merged
        self._save(self.state_path, self.state)
        return len(items)

    def describe(self) -> dict:
        """Identidade do que está sendo validado (sempre recalculada, inclusive com reuso)."""
        sel = self.repo / SELECTOR_REL
        text = sel.read_text(encoding="utf-8") if sel.is_file() else ""
        skill = (self.repo / SKILL_REL / "SKILL.md")
        st = skill.read_text(encoding="utf-8") if skill.is_file() else ""
        m = re.search(r'^SELECTOR_VERSION\s*=\s*"([^"]+)"', text, re.M)
        sv = re.search(r"^version:\s*(\S+)", st, re.M)
        porcelain = subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=self.repo,
                                   capture_output=True, text=True).stdout   # sem strip: coluna 1 é espaço
        changed = [l[3:] for l in porcelain.splitlines() if l]
        return {"selector_version": m.group(1) if m else None, "selector_sha256": sha_file(sel),
                "skill_version": sv.group(1) if sv else None,
                "changed_files": {f: sha_file(self.repo / f) for f in changed}}

    # -- execution
    def _open_run(self, force: bool) -> dict:
        runs_dir = self.state_dir / "runs"
        runs_dir.mkdir(exist_ok=True)
        if not force:
            for d in sorted(runs_dir.iterdir(), reverse=True):
                prog = self._load(d / "progress.json", None)
                if prog and not prog.get("completed"):
                    self.run_id, self.run_dir = prog["run_id"], d
                    return prog                      # retoma execução interrompida
                break
        self.run_id = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.run_dir = runs_dir / self.run_id
        self.run_dir.mkdir()
        return {"run_id": self.run_id, "started": now(), "results": {}, "completed": False}

    def execute(self, only: Optional[List[str]] = None, force: bool = False) -> dict:
        prog = self._open_run(force)
        resumed = bool(prog.get("results"))
        self._sandbox = Sandbox(self.run_dir / "sandbox")
        prog.update(head=git(self.repo, "rev-parse", "HEAD"),
                    branch=git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"),
                    resumed=resumed)
        self.ctx.update(self.describe())
        selected = [c for c in self.order if not only or c in only]
        for cid in selected:
            check = self.checks[cid]
            fp = self.fingerprint(check)
            done = prog["results"].get(cid)
            if done and done.get("fingerprint") == fp and not check.volatile:
                self.results[cid] = done
                continue
            self.results[cid] = self._run_one(check, fp, force)
            prog["results"][cid] = self.results[cid]
            self._save(self.run_dir / "progress.json", prog)
        prog.update(completed=True, ended=now(), final=self.final_state())
        self._save(self.run_dir / "progress.json", prog)
        self._commit(prog)
        return prog

    def _run_one(self, check: Check, fp: str, force: bool) -> dict:
        base = {"id": check.id, "title": check.title, "category": check.category, "fingerprint": fp,
                "started": now()}
        ev_id = EVIDENCE_FOR.get(check.category)
        ev = self.results.get(ev_id, {}) if ev_id else {}
        if ev.get("state") in (PASS, FIXED):
            res = Result(SKIPPED, "não executada pelo runner: feita com autorização explícita fora dele; "
                                  f"evidência verificada por {ev_id}: {ev.get('summary')}")
            base["skipped_by_evidence"] = ev_id
        elif check.category not in RUNNABLE:
            res = Result(BLOCKED, check.blocked_reason or f"categoria {check.category} exige autorização explícita")
        else:
            failed_deps = [d for d in check.deps if self.results.get(d, {}).get("state") not in (PASS, FIXED)]
            prev = None if force else self.reusable(check, fp)
            if prev:
                return {**prev, "reused_from": prev.get("run"), "reused": True}
            if failed_deps:
                res = Result(BLOCKED, f"dependência não aprovada: {', '.join(failed_deps)}")
            else:
                try:
                    res = check.fn(self) if check.fn else Result(SKIPPED, "sem implementação")
                except Exception as exc:   # falha do próprio check = FAIL com evidência
                    import traceback
                    res = Result(FAIL, f"exceção no check: {type(exc).__name__}: {exc}",
                                 log=traceback.format_exc(),
                                 findings=[{"tool": "validation_runner", "test": check.id,
                                            "file": "validation_runner.py", "cause": type(exc).__name__}])
        evidence = self.run_dir / f"{check.id}.log"
        evidence.write_text(json.dumps({"summary": res.summary, "data": res.data}, ensure_ascii=False,
                                       indent=1, default=str) + "\n\n" + res.log, encoding="utf-8")
        out = {**base, "state": res.state, "summary": res.summary, "data": res.data,
               "evidence": str(evidence), "evidence_sha256": sha_file(evidence), "run": self.run_id,
               "ended": now(), "reused": False}
        if res.state == FAIL:
            out["findings"] = self._finding_keys(check, res)
        elif res.state == PASS:
            fixed = self._resolve_findings(check.id)
            if fixed:
                out["state"] = FIXED
                out["fixed_findings"] = fixed
        return out

    def final_state(self) -> str:
        states = {r["state"] for r in self.results.values()}
        if FAIL in states:
            return FAIL
        blocked_runnable = [r for cid, r in self.results.items()
                            if r["state"] == BLOCKED and r["category"] in RUNNABLE
                            and cid not in EVIDENCE_FOR.values()]   # evidência ausente ≠ check bloqueado
        if blocked_runnable:
            return BLOCKED
        blocked = {r["category"] for r in self.results.values() if r["state"] == BLOCKED}
        if "live" in blocked:
            return "OFFLINE_VALIDATED_LIVE_PENDING"
        if blocked:
            return "VALIDATED_PENDING_AUTHORIZATION"   # só instalação/publicação aguardam autorização
        if any(r.get("skipped_by_evidence") for r in self.results.values()):
            # LIVE/instalação/publicação feitas fora do runner e conferidas — nunca vira PASS.
            return "VALIDATED_DEPLOYED"
        return PASS

    def _commit(self, prog: dict) -> None:
        if prog["final"] != FAIL:
            self.manifest = {"run": self.run_id, "completed": prog["ended"], "head": prog["head"],
                             "checks": {cid: r for cid, r in self.results.items()}}
        else:   # manifesto guarda só o que passou; FAIL nunca é reutilizado
            checks = dict(self.manifest.get("checks", {}))
            checks.update({cid: r for cid, r in self.results.items() if r["state"] in (PASS, FIXED, SKIPPED)})
            self.manifest = {**self.manifest, "checks": checks}
        self._save(self.manifest_path, self.manifest)
        self.state["runs"].append({
            "run": self.run_id, "started": prog["started"], "ended": prog["ended"], "head": prog["head"],
            "branch": prog["branch"], "resumed": prog.get("resumed", False), "final": prog["final"],
            "context": self.ctx, "results": {c: {"state": r["state"], "reused": r.get("reused", False),
                                                 "summary": r["summary"][:200]}
                                             for c, r in self.results.items()}})
        self._save(self.state_path, self.state)
        (self.state_dir / "FINAL_REPORT.md").write_text(render_report(self, prog), encoding="utf-8")


# --------------------------------------------------------------------------- checks
def _skill(r: Runner) -> Path:
    return r.repo / SKILL_REL


def check_git(r: Runner) -> Result:
    branch = git(r.repo, "rev-parse", "--abbrev-ref", "HEAD")
    head = git(r.repo, "rev-parse", "HEAD")
    base_full = git(r.repo, "rev-parse", "--verify", f"{r.base}^{{commit}}") if r.base else ""
    is_anc = bool(base_full) and subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_full, head], cwd=r.repo).returncode == 0
    status = git(r.repo, "status", "--porcelain")
    commits = git(r.repo, "log", "--oneline", f"{base_full}..{head}") if base_full else ""
    data = {"branch": branch, "head": head, "base": base_full, "base_is_ancestor": is_anc,
            "commits_after_base": commits.splitlines(), "worktree": status.splitlines()}
    r.ctx.update(head=head, branch=branch, worktree=status.splitlines())
    problems = []
    if r.branch and branch != r.branch:
        problems.append(f"branch {branch} ≠ esperada {r.branch}")
    if r.base and not is_anc:
        problems.append(f"base {r.base} não é ancestral do HEAD")
    if problems:
        return Result(FAIL, "; ".join(problems), data,
                      [{"tool": "env", "test": "git", "file": ".git", "cause": p} for p in problems])
    return Result(PASS, f"{branch} @ {head[:12]} (base {r.base} ancestral; {len(data['worktree'])} "
                        f"arquivo(s) com mudança local)", data)


# Caminho CONCRETO de produção (usuário ou perfil com nome). Exemplos com placeholder
# (`~/.hermes/profiles/<perfil>`) são documentação e não casam.
PROD_PATTERNS = [r"/home/[a-z_][\w-]*/", r"\.hermes/profiles/[A-Za-z0-9_-]", r'"profiles"\s*/\s*"\w']


def check_paths(r: Runner) -> Result:
    hits = []
    for p in sorted(_skill(r).rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if any(re.search(rx, line) for rx in PROD_PATTERNS):
                hits.append(f"{p.relative_to(r.repo)}:{i}: {line.strip()[:120]}")
    if hits:
        return Result(FAIL, f"{len(hits)} caminho(s) de produção no código da skill", {"hits": hits},
                      [{"tool": "env", "test": "paths", "file": h.split(':')[0], "cause": "caminho de produção"}
                       for h in hits])
    return Result(PASS, "nenhum caminho de produção codificado em scripts/ ou tests/")


def check_version(r: Runner) -> Result:
    text = (r.repo / SELECTOR_REL).read_text(encoding="utf-8")
    m = re.search(r'^SELECTOR_VERSION\s*=\s*"([^"]+)"', text, re.M)
    skill = (_skill(r) / "SKILL.md").read_text(encoding="utf-8")
    sv = re.search(r"^version:\s*(\S+)", skill, re.M)
    data = {"selector_version": m.group(1) if m else None, "skill_version": sv.group(1) if sv else None,
            "selector_sha256": sha_file(r.repo / SELECTOR_REL)}
    r.ctx.update(data)
    want = CHECK_PARAMS["expected_selector_version"]
    if data["selector_version"] != want:
        return Result(FAIL, f"banner {data['selector_version']} ≠ {want}", data,
                      [{"tool": "env", "test": "version", "file": SELECTOR_REL, "cause": "banner"}])
    return Result(PASS, f"banner {want}, SKILL {data['skill_version']}, seletor {data['selector_sha256'][:16]}…", data)


def check_compile(r: Runner) -> Result:
    errs = []
    for p in sorted(_skill(r).rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        try:
            py_compile.compile(str(p), cfile=str(r.sandbox.tmp / "pyc" / (p.name + "c")), doraise=True)
        except py_compile.PyCompileError as exc:
            errs.append(str(exc))
    if errs:
        return Result(FAIL, f"{len(errs)} arquivo(s) não compilam", {"errors": errs},
                      [{"tool": "py_compile", "file": e.split(",")[0][:80], "cause": "sintaxe"} for e in errs])
    return Result(PASS, "todos os .py da skill compilam")


def check_ruff(r: Runner) -> Result:
    ruff = shutil.which("ruff") or next((str(p) for p in (Path(sys.executable).parent / "ruff",)
                                         if p.exists()), None)
    if not ruff:
        return Result(SKIPPED, "ruff não instalado localmente (uvx baixaria da rede: proibido offline)")
    rc, out = r.sandbox.run([ruff, "check", "--no-cache", "--select", "F,E9", SKILL_REL], r.repo, 120)
    if rc != 0:
        return Result(FAIL, "ruff F/E9 acusou problemas", {"rc": rc}, [{"tool": "ruff", "cause": "lint"}], out)
    return Result(PASS, "ruff F/E9 limpo", log=out)


def _run_tests(r: Runner, rel: str, extra_env: Optional[dict] = None, cwd: Optional[Path] = None):
    cwd = cwd or r.repo
    rc, out = r.sandbox.run([r.python, "-B", rel], cwd, timeout=1200, extra_env=extra_env)
    res = parse_unittest(out)
    res["rc"] = rc
    res["net_attempts"] = r.sandbox.net_attempts()
    return res, out


def check_unified(r: Runner) -> Result:
    p = CHECK_PARAMS
    res, out = _run_tests(r, f"{SKILL_REL}/tests/test_v5_unified.py")
    xf = [n for n, _ in res["expected_failure_tests"]]
    data = {k: res[k] for k in ("ran", "ok", "failures", "errors", "expected_failures", "skipped", "rc")}
    data["expected_failure_tests"] = xf
    data["t12_tests"] = sorted({n for n, c in res["passed"] if ".T12V526Interactions." in c})
    problems = []
    if not res["ok"]:
        problems += [f"não passa: {n} ({c})" for n, c in res["not_passing"]] or ["suíte não OK"]
    if res["ran"] != p["expected_unified_tests"]:
        problems.append(f"{res['ran']} testes ≠ {p['expected_unified_tests']} esperados (explicar a mudança)")
    if res["expected_failures"] != 1 or xf != [p["a1_test"]]:
        problems.append(f"expected failures {res['expected_failures']} {xf} ≠ só A1")
    if res["skipped"]:
        problems.append(f"{res['skipped']} teste(s) pulado(s)")
    if res["net_attempts"]:
        problems.append(f"tentativa de rede: {res['net_attempts'][:3]}")
    if problems:
        return Result(FAIL, "; ".join(problems)[:500], data,
                      [{"tool": "test_v5_unified", "test": pr.split(":")[-1].strip()[:80],
                        "file": f"{SKILL_REL}/tests/test_v5_unified.py", "cause": pr[:120]} for pr in problems], out)
    return Result(PASS, f"Ran {res['ran']} — OK (expected failures=1: A1); T12={len(data['t12_tests'])}", data, log=out)


def check_markers(r: Runner) -> Result:
    """Política: nenhum expectedFailure além do A1 e nenhum skip nos testes da skill."""
    counts = {}
    for p in sorted((_skill(r) / "tests").glob("*.py")):
        t = p.read_text(encoding="utf-8")
        counts[p.name] = {"expectedFailure": len(re.findall(r"@unittest\.expectedFailure|@expectedFailure", t)),
                          "skip": len(re.findall(r"@unittest\.skip|\.skipTest\(|@skip\b|pytest\.mark\.skip", t))}
    xf = sum(c["expectedFailure"] for c in counts.values())
    sk = sum(c["skip"] for c in counts.values())
    if xf != 1 or sk:
        return Result(FAIL, f"expectedFailure={xf} (esperado 1: A1), skip={sk}", counts,
                      [{"tool": "markers", "file": f, "cause": f"xf={c['expectedFailure']} skip={c['skip']}"}
                       for f, c in counts.items() if c["expectedFailure"] or c["skip"]])
    return Result(PASS, "1 expectedFailure (A1), nenhum skip", counts)


SECRET_RX = {"cf_account_id": r"/accounts/[0-9a-f]{32}", "bearer": r"[Bb]earer\s+[A-Za-z0-9._-]{12,}",
             "openai_sk": r"\bsk-[A-Za-z0-9_-]{16,}", "nvidia": r"nvapi-[A-Za-z0-9_-]{16,}",
             "google": r"AIza[0-9A-Za-z_-]{30,}", "openrouter": r"sk-or-[A-Za-z0-9-]{16,}"}


def check_fixture_secrets(r: Runner) -> Result:
    hits = {}
    for p in sorted((_skill(r) / "tests" / "fixtures").glob("*.json")):
        t = p.read_text(encoding="utf-8", errors="replace")
        found = {k: len(re.findall(rx, t)) for k, rx in SECRET_RX.items() if re.search(rx, t)}
        if found:
            hits[p.name] = found
    if hits:
        return Result(FAIL, f"possíveis segredos em fixtures: {hits}", hits,
                      [{"tool": "fixtures", "file": f, "cause": ",".join(v)} for f, v in hits.items()])
    return Result(PASS, "fixtures sem padrões de credencial/ID de conta")


def check_invariants(r: Runner) -> Result:
    res, out = _run_tests(r, f"{SKILL_REL}/tests/test_round_invariants.py")
    data = {k: res[k] for k in ("ran", "ok", "failures", "errors", "rc", "net_attempts")}
    if not res["ok"] or res["net_attempts"]:
        return Result(FAIL, "invariantes de rodada violados", data,
                      [{"tool": "test_round_invariants", "file": SELECTOR_REL, "cause": l[:120]}
                       for l in re.findall(r"AssertionError: (.*)", out)[:5]] or
                      [{"tool": "test_round_invariants", "cause": "falha"}], out)
    return Result(PASS, f"200 rodadas aleatórias: invariantes mantidos ({res['ran']} teste)", data, log=out)


MUTANTS = [
    ("sem_replay_do_registro", "    if _ROUND_PROBES is not None and key in _ROUND_PROBES:\n",
     "    if False:\n"),
    ("gate_e_refs_antigas", "    if moa_refs is not None:\n        ref_cfg = []\n",
     "    if moa_refs:\n        ref_cfg = []\n"),
    ("sem_teto_de_probes", 'if _ROUND_PROBES is not None and _ROUND_COUNTERS["http_probes"] >= PROBE_ROUND_BUDGET:',
     'if _ROUND_PROBES is not None and _ROUND_COUNTERS["http_probes"] >= PROBE_ROUND_BUDGET + 10**6:'),
    ("familia_reprovada_volta", "            and m.get(\"_source\") not in _ROUND_DEAD_SOURCES]\n",
     "            or True]\n"),
]
EXTRA_MUTATION = {"gate_e_refs_antigas": ('    if skip_probe:\n        return "--skip-probe: nada foi sondado"\n',
                                          "    return None\n")}


def check_mutants(r: Runner) -> Result:
    """Os testes têm dente: cada mutante (defeito reintroduzido numa cópia) precisa ser pego por
    alguma suíte da skill (test_v5_unified ou test_round_invariants)."""
    src = (r.repo / SELECTOR_REL).read_text(encoding="utf-8")
    killed, survived, stale = {}, [], []
    for name, old, new in MUTANTS:
        if src.count(old) != 1:
            stale.append(name)
            continue
        text = src.replace(old, new)
        if name in EXTRA_MUTATION:
            o2, n2 = EXTRA_MUTATION[name]
            if text.count(o2) != 1:
                stale.append(name)
                continue
            text = text.replace(o2, n2)
        work = r.sandbox.tmp / f"mutant_{name}"
        shutil.rmtree(work, ignore_errors=True)
        shutil.copytree(_skill(r), work, ignore=shutil.ignore_patterns("__pycache__"))
        (work / "scripts" / Path(SELECTOR_REL).name).write_text(text, encoding="utf-8")
        by = {}
        for suite in ("tests/test_v5_unified.py", "tests/test_round_invariants.py"):
            res, out = _run_tests(r, suite, cwd=work)
            if not res["ok"]:
                msg = re.findall(r"AssertionError: (.{0,120})", out)
                by[suite] = (res["not_passing"][:3], msg[0] if msg else f"rc={res['rc']}")
        if by:
            killed[name] = by
        else:
            survived.append(name)
        shutil.rmtree(work, ignore_errors=True)
    data = {"killed": killed, "survived": survived, "stale": stale}
    if survived or stale:
        return Result(FAIL, f"mutantes sobreviventes {survived}, mutações desatualizadas {stale}", data,
                      [{"tool": "mutants", "test": n, "file": SELECTOR_REL, "cause": "sobreviveu"} for n in survived]
                      + [{"tool": "mutants", "test": n, "file": "validation_runner.py", "cause": "mutação desatualizada"}
                         for n in stale])
    return Result(PASS, f"{len(killed)}/{len(MUTANTS)} mutantes mortos pelas suítes", data)


def check_tools_tests(r: Runner) -> Result:
    res, out = _run_tests(r, f"{SKILL_REL}/tests/test_audit_tools.py")
    data = {k: res[k] for k in ("ran", "ok", "failures", "errors", "rc", "net_attempts")}
    if not res["ok"] or res["net_attempts"]:
        return Result(FAIL, "testes das ferramentas falharam", data,
                      [{"tool": "test_audit_tools", "test": n, "file": f"{SKILL_REL}/tests/test_audit_tools.py",
                        "cause": "falha"} for n, _ in res["not_passing"]] or [{"tool": "test_audit_tools", "cause": "rede"}],
                      out)
    return Result(PASS, f"Ran {res['ran']} — OK", data, log=out)


def check_critico(r: Runner) -> Result:
    rc, out = r.sandbox.run([r.python, "-B", f"{SKILL_REL}/scripts/critico_fallbacks.py"], r.repo, 600)
    try:
        data = json.loads(out[out.index("{"):])
    except ValueError:
        data = {"raw": out[-2000:]}
    nets = r.sandbox.net_attempts()
    if rc != 0 or data.get("veredito") != "PASS" or nets:
        return Result(FAIL, f"critico_fallbacks rc={rc} veredito={data.get('veredito')}", data,
                      [{"tool": "critico_fallbacks", "file": SELECTOR_REL, "cause": str(data.get("criterios"))[:120]}],
                      out)
    return Result(PASS, f"exit 3, estado intacto, {data.get('probes')} probes sem repetição, sem efeitos colaterais",
                  data, log=out)


def check_compare_v525(r: Runner) -> Result:
    """Os testes de regressão DISCRIMINAM: na V5.2.5 (cópia isolada) falham os que devem falhar."""
    p = CHECK_PARAMS
    work = r.sandbox.tmp / "v525"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    arch = r.sandbox.tmp / "v525.tar"
    subprocess.run(["git", "archive", "-o", str(arch), p["v525_commit"], f"{SKILL_REL}/scripts"],
                   cwd=r.repo, check=True)
    with tarfile.open(arch) as tf:
        tf.extractall(work, filter="data")
    shutil.copytree(_skill(r) / "tests", work / SKILL_REL / "tests", ignore=shutil.ignore_patterns("__pycache__"))
    sel_sha = sha_file(work / SELECTOR_REL)
    res, out = _run_tests(r, f"{SKILL_REL}/tests/test_v5_unified.py", cwd=work)
    shutil.rmtree(work, ignore_errors=True)
    not_passing = sorted(n for n, _ in res["not_passing"])
    b1_failing = [n for n in not_passing if n.startswith("test_b1_")]
    data = {"selector_sha256": sel_sha, "failures": res["failures"], "errors": res["errors"],
            "ran": res["ran"], "not_passing": not_passing}
    problems = []
    if sel_sha != p["v525_selector_sha256"]:
        problems.append(f"seletor da V5.2.5 com sha {sel_sha} inesperado")
    if b1_failing:
        problems.append(f"B1 falha na V5.2.5 ({b1_failing}) — o defeito era só do teste")
    if (res["failures"], res["errors"]) != tuple(p["v525_fail_err"]):
        problems.append(f"V5.2.5: {res['failures']}F/{res['errors']}E ≠ {p['v525_fail_err']} registrados")
    if problems:
        return Result(FAIL, "; ".join(problems), data,
                      [{"tool": "compare_v525", "cause": pr[:120]} for pr in problems], out)
    return Result(PASS, f"V5.2.5: {res['failures']} falhas + {res['errors']} erros nos testes de regressão; "
                        f"B1 passa (defeito só do teste)", data, log=out)


def check_docs(r: Runner) -> Result:
    skill = (_skill(r) / "SKILL.md").read_text(encoding="utf-8")
    audit = (_skill(r) / "references" / "V5_TEST_AUDIT_20261127.md").read_text(encoding="utf-8")
    sel_sha = sha_file(r.repo / SELECTOR_REL) or ""
    uni = r.results.get("tests.unified", {}).get("data", {})
    ac = (_skill(r) / "scripts" / "audit_copies.py").read_text(encoding="utf-8")
    problems = []
    if sel_sha[:16] not in skill:
        problems.append("SKILL.md não cita o sha256 atual do seletor")
    if sel_sha not in audit:
        problems.append("V5_TEST_AUDIT_20261127.md não cita o sha256 atual do seletor")
    if sel_sha not in ac:
        problems.append("audit_copies.KNOWN não tem o sha256 atual do seletor")
    if uni.get("ran") and f"{uni['ran']} testes" not in audit and f"Ran {uni['ran']} tests" not in audit:
        problems.append(f"relatório de auditoria não registra os {uni.get('ran')} testes")
    t12 = len(uni.get("t12_tests", []))
    if t12 and f"`T12V526Interactions` tem **{t12}**" not in audit:
        problems.append(f"relatório não registra {t12} testes T12")
    ver = CHECK_PARAMS["expected_selector_version"]
    live_ok = r.results.get("live.evidence", {}).get("state") in (PASS, FIXED)
    for name, text in (("SKILL.md", skill), ("V5_TEST_AUDIT_20261127.md", audit)):
        for line in text.splitlines():
            if not live_ok and ver in line and re.search(r"LIVE", line) and \
               re.search(r"\b(aprovad|validad|conclu)", line, re.I) and not re.search(r"pendente|não|nenhuma", line, re.I):
                problems.append(f"{name}: possível afirmação de LIVE da {ver} sem evidência: {line.strip()[:100]}")
    live = r.results.get("live.evidence", {})
    if live.get("state") in (PASS, FIXED):
        name = Path(live["data"]["dir"]).name
        if name not in audit:
            problems.append(f"relatório não cita a evidência LIVE verificada ({name})")
    elif "pendente" not in skill.lower() or "pendente" not in audit.lower():
        problems.append(f"documentação não marca a LIVE da {ver} como pendente")
    if problems:
        return Result(FAIL, "; ".join(problems)[:600], {"problems": problems},
                      [{"tool": "docs", "file": "docs", "cause": pr[:120]} for pr in problems])
    return Result(PASS, "SKILL.md, relatório, audit_copies e testes coerentes com o seletor atual")


def check_diff(r: Runner) -> Result:
    p = subprocess.run(["git", "diff", "--check"], cwd=r.repo, capture_output=True, text=True)
    q = subprocess.run(["git", "diff", "--check", "--cached"], cwd=r.repo, capture_output=True, text=True)
    out = (p.stdout + q.stdout).strip()
    if out:
        return Result(FAIL, "git diff --check acusou problemas", {}, [{"tool": "git", "cause": "whitespace"}], out)
    return Result(PASS, "git diff --check limpo")


def check_live_evidence(r: Runner) -> Result:
    """Confere a evidência de uma rodada LIVE feita FORA do runner (com autorização): o seletor
    sondado é o atual, nada proposto sem aprovação, nenhuma rota 2x, teto respeitado, nenhum
    segredo nos resultados, HOME descartável removido e produção igual à da auditoria offline."""
    d = r.live_dir
    if not d:
        return Result(BLOCKED, "sem evidência LIVE (--live-evidence DIR)")
    summ_p, hashes_p = d / "results" / "summary.json", d / "hashes_inicio.txt"
    if not summ_p.is_file() or not hashes_p.is_file():
        return Result(BLOCKED, f"evidência LIVE incompleta em {d}")
    s = json.loads(summ_p.read_text(encoding="utf-8"))
    sel_sha = sha_file(r.repo / SELECTOR_REL) or ""
    hashes = hashes_p.read_text(encoding="utf-8")
    if sel_sha not in hashes:
        return Result(BLOCKED, f"evidência LIVE em {d.name} é de outro seletor (atual {sel_sha[:16]}…): "
                               "falta LIVE desta versão", {"dir": str(d)})
    checks = {
        "seletor_sondado_e_o_atual": sel_sha in hashes,
        "rc_0": s.get("rc") == 0,
        "nada_proposto_sem_aprovacao": s.get("propostos_sem_aprovacao") == {},
        "gate_final_sem_aviso": s.get("gate_final_avisos") == [],
        "nenhuma_rota_2x": s.get("rotas_sondadas_2x") == 0,
        "teto_respeitado": (s.get("probes") or 0) <= (s.get("teto_probes") or 0),
        "sem_segredos_nos_resultados": s.get("segredos_em_resultados") == 0,
        "home_descartavel_removido": s.get("home_descartavel_removido") is True,
        "producao_igual_a_auditoria": s.get("producao_vs_ultima_auditoria") == [],
    }
    data = {"dir": str(d), "criterios": checks, "summary_sha256": sha_file(summ_p),
            **{k: s.get(k) for k in ("modo", "probes", "probes_aprovados", "chamadas_http", "propostos",
                                     "fontes_desligadas", "mesmas_rotas_que_01_12")}}
    bad = [k for k, ok in checks.items() if not ok]
    if bad:
        return Result(FAIL, f"evidência LIVE reprovada: {bad}", data,
                      [{"tool": "live", "test": k, "file": str(summ_p), "cause": k} for k in bad])
    return Result(PASS, f"LIVE ({s.get('modo')}): rc 0, {s.get('probes')} probes, "
                        f"{len(s.get('propostos') or {})} papéis propostos, todos aprovados", data)


def check_install_evidence(r: Runner) -> Result:
    """Instalação feita fora do runner: toda cópia do seletor em produção (leitura) é a atual."""
    sel_sha = sha_file(r.repo / SELECTOR_REL)
    copies = {k: v["sha256"] for k, v in prod_snapshot().items()
              if k.endswith("hermes-free-model-selector-v5.py")}
    data = {"selector_sha256": sel_sha, "copies": copies}
    if not copies:
        return Result(BLOCKED, "nenhuma cópia instalada do seletor encontrada", data)
    other = sorted(k for k, v in copies.items() if v != sel_sha)
    if other:
        return Result(BLOCKED, f"{len(other)}/{len(copies)} cópia(s) instalada(s) com outro seletor: "
                               f"{', '.join(other)}", data)
    return Result(PASS, f"{len(copies)} cópias instaladas = seletor atual ({sel_sha[:16]}…)", data)


def check_publish_evidence(r: Runner) -> Result:
    """Publicação feita fora do runner: refs locais de origin (sem rede; atualize com git fetch)."""
    head = git(r.repo, "rev-parse", "HEAD")
    branch = git(r.repo, "rev-parse", "--abbrev-ref", "HEAD")
    def ref(name: str) -> str:
        p = subprocess.run(["git", "rev-parse", "--verify", "-q", name], cwd=r.repo, capture_output=True, text=True)
        return p.stdout.strip()
    remote_branch, remote_main = ref(f"refs/remotes/origin/{branch}"), ref("refs/remotes/origin/main")
    in_main = bool(remote_main) and subprocess.run(
        ["git", "merge-base", "--is-ancestor", head, remote_main], cwd=r.repo).returncode == 0
    dirty = [l for l in subprocess.run(["git", "status", "--porcelain"], cwd=r.repo, capture_output=True,
                                       text=True).stdout.splitlines() if l.strip()]
    data = {"head": head, "branch": branch, "origin_branch": remote_branch, "origin_main": remote_main,
            "head_in_origin_main": in_main, "worktree": dirty}
    if dirty:
        return Result(BLOCKED, f"{len(dirty)} arquivo(s) com mudança local não publicada", data)
    if remote_branch == head or in_main:
        where = "origin/main" if in_main else f"origin/{branch}"
        return Result(PASS, f"HEAD {head[:12]} publicado em {where}", data)
    return Result(BLOCKED, f"HEAD {head[:12]} não está em origin/{branch} nem em origin/main "
                           "(refs locais; rode git fetch)", data)


def prod_snapshot() -> dict:
    """Leitura (nunca escrita) dos artefatos de produção que esta auditoria não pode tocar:
    toda cópia do seletor e todo config.yaml sob ~/.hermes, e o estado git de ~/Hermes."""
    root = Path.home() / ".hermes"
    paths = [root / "config.yaml"]
    skip = {"hermes-agent", "cache", "node_modules", ".git", "venv", ".venv", "sessions", "logs",
            "audio_cache", "image_cache", "checkpoints", "backups", "plugins"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        here = Path(dirpath)
        if "hermes-free-model-selector-v5.py" in filenames:
            paths.append(here / "hermes-free-model-selector-v5.py")
        if here.parent.name == "profiles" and "config.yaml" in filenames:
            paths.append(here / "config.yaml")
    snap = {str(p.relative_to(Path.home())): {"sha256": sha_file(p),
                                               "mtime": p.stat().st_mtime if p.exists() else None}
            for p in sorted(set(paths))}
    hermes = Path.home() / "Hermes"
    if (hermes / ".git").exists():
        snap["~/Hermes (git)"] = {"head": git(hermes, "rev-parse", "HEAD"),
                                  "status_sha256": sha_bytes(git(hermes, "status", "--porcelain").encode())}
    return snap


def check_prod(r: Runner) -> Result:
    before = r.ctx.get("prod_before") or prod_snapshot()
    after = prod_snapshot()
    changed = sorted(k for k in after if after[k] != before.get(k))
    data = {"before": before, "after": after, "changed": changed}
    if changed:
        return Result(FAIL, f"produção mudou durante a auditoria: {changed}", data,
                      [{"tool": "prod", "file": k, "cause": "alterado"} for k in changed])
    return Result(PASS, "produção idêntica do início ao fim da execução (somente leitura)", data)


CHECK_PARAMS = {
    "expected_selector_version": "5.2.7",
    "expected_unified_tests": 84,
    "a1_test": "test_order_independent_v51",   # defeito A1 da seleção V5.1 (rollback)
    "v525_commit": "640d7fc",
    "v525_selector_sha256": "9ccec568d75c5fd8fc47a6362d074a66dee5bd6a9e784f4df9d09547a5092d2d",
    "v525_fail_err": [13, 10],   # 10F/10E das regressões 5.2.6 + 3F de T13 (gravação/backup, 5.2.7)
}


def build_checks() -> List[Check]:
    S, T, SC = SKILL_REL, f"{SKILL_REL}/tests", f"{SKILL_REL}/scripts"
    code = [f"{SC}/*.py", f"{T}/*.py", f"{T}/fixtures/*.json"]
    return [
        Check("env.git", "static", "Clone, branch, HEAD e base", check_git, volatile=True),
        Check("env.paths", "static", "Sem caminhos de produção no código", check_paths, [f"{SC}/*.py", f"{T}/*.py"]),
        Check("env.version", "static", "Banner e versões", check_version, [f"{SC}/*.py", f"{S}/SKILL.md"],
              params={"v": CHECK_PARAMS["expected_selector_version"]}),
        Check("sel.compile", "static", "Compilação de todos os .py", check_compile, [f"{SC}/*.py", f"{T}/*.py"]),
        Check("sel.ruff", "static", "ruff F/E9 (se instalado localmente)", check_ruff, [f"{SC}/*.py", f"{T}/*.py"]),
        Check("tests.markers", "static", "Nenhum expectedFailure novo / nenhum skip", check_markers, [f"{T}/*.py"]),
        Check("tests.fixture_secrets", "static", "Fixtures sem credenciais", check_fixture_secrets, [f"{T}/fixtures/*.json"]),
        Check("tests.unified", "offline", "Suíte test_v5_unified (79)", check_unified, code, ["sel.compile"],
              params={k: CHECK_PARAMS[k] for k in ("expected_unified_tests", "a1_test")}),
        Check("tests.invariants", "offline", "Invariantes de rodada (200 sementes)", check_invariants, code, ["sel.compile"]),
        Check("tests.mutants", "offline", "Mutantes mortos pelas suítes", check_mutants, code,
              ["tests.unified", "tests.invariants"], params={"mutants": [m[0] for m in MUTANTS]}),
        Check("tools.tests", "offline", "Testes de audit_copies, critico_fallbacks e runner", check_tools_tests, code,
              ["sel.compile"]),
        Check("tools.critico", "offline", "critico_fallbacks.py contra o seletor atual", check_critico, code, ["sel.compile"]),
        Check("tests.compare_v525", "offline", "Regressões discriminam a V5.2.5 (cópia isolada)", check_compare_v525,
              code, ["tests.unified"], params={k: CHECK_PARAMS[k] for k in ("v525_commit", "v525_selector_sha256",
                                                                             "v525_fail_err")}),
        Check("live.evidence", "static", "Evidência da rodada LIVE (se houver)", check_live_evidence,
              [SELECTOR_REL], volatile=True),
        Check("docs.coherence", "static", "Documentação coerente com código e testes", check_docs,
              code + [f"{S}/SKILL.md", f"{S}/references/*.md"], ["tests.unified"],
              params={"live_dir": "dinâmico"}, volatile=True),
        Check("docs.diff_check", "static", "git diff --check", check_diff, ["**/*"], volatile=True),
        Check("prod.untouched", "static", "Produção intocada (leitura)", check_prod, volatile=True),
        Check("live.round", "live", "Rodada LIVE controlada da versão atual",
              blocked_reason="consome cota real dos provedores: exige autorização explícita"),
        Check("install.evidence", "static", "Evidência de instalação (cópias de produção, leitura)",
              check_install_evidence, [SELECTOR_REL], volatile=True),
        Check("publish.evidence", "static", "Evidência de publicação (refs locais de origin)",
              check_publish_evidence, volatile=True),
        Check("operational.install", "operational", "Instalação em produção / cron",
              blocked_reason="altera produção: exige autorização explícita"),
        Check("publish.push_branch", "publish", "Commit + push da branch",
              blocked_reason="publicação: exige autorização explícita"),
    ]


# --------------------------------------------------------------------------- report
def render_report(r: Runner, prog: dict) -> str:
    L = [f"# Validação contínua free-llm-v5 — relatório consolidado", "",
         f"- Execução: `{r.run_id}` ({prog['started']} → {prog['ended']}){' — retomada' if prog.get('resumed') else ''}",
         f"- Clone: `{r.repo}` — branch `{prog['branch']}` — HEAD `{prog['head']}`",
         f"- Base funcional: `{r.base}` — runner sha256 `{r.self_sha[:16]}…`",
         f"- Seletor: `{r.ctx.get('selector_version')}` sha256 `{r.ctx.get('selector_sha256')}` — SKILL `{r.ctx.get('skill_version')}`",
         f"- **Estado final: `{prog['final']}`**", "",
         "## Verificações", "", "| ID | Cat. | Estado | Reuso | Resumo |", "|---|---|---|---|---|"]
    for cid in r.order:
        x = r.results.get(cid)
        if not x:
            continue
        reuse = f"de `{x.get('reused_from')}`" if x.get("reused") else "—"
        L.append(f"| `{cid}` | {x['category']} | **{x['state']}** | {reuse} | {x['summary'].replace('|', '/')[:220]} |")
    L += ["", "## Falhas registradas", ""]
    fs = sorted(r.state["findings"].values(), key=lambda f: (f.get("status") != "open", f["id"]))
    if not fs:
        L.append("Nenhuma.")
    else:
        L += ["| ID | Status | Ferramenta | Arquivo/função | Causa | Resolução | Regressão | Validado por |",
              "|---|---|---|---|---|---|---|---|"]
        cell = lambda v, n=200: str(v or "").replace("|", "/").replace("\n", " ")[:n]
        for f in fs:
            vb = f.get("validated_by") or {}
            L.append(f"| `{f['id']}` | {f['status']} | {cell(f.get('tool'))} | {cell(f.get('file'))} "
                     f"{cell(f.get('function'))} | {cell(f.get('cause'))} | {cell(f.get('resolution'), 260)} | "
                     f"{cell(f.get('regression'))} | {cell(vb.get('check'))} `{cell(vb.get('run'))}` |")
    L += ["", "## Arquivos alterados no clone (vs HEAD) e sha256", ""]
    L += [f"- `{f}` — `{h}`" for f, h in sorted((r.ctx.get("changed_files") or {}).items())] or ["Nenhum."]
    L += ["", "## Produção", ""]
    pr = r.results.get("prod.untouched", {}).get("data", {})
    for k, v in (pr.get("after") or {}).items():
        L.append(f"- `{k}`: {json.dumps(v, default=str)[:160]}")
    L += ["", "## Bloqueado por autorização", ""]
    L += [f"- `{c}`: {r.results[c]['summary']}" for c in r.order
          if c in r.results and r.results[c]["state"] == BLOCKED] or ["Nada."]
    L += ["", "Evidências por verificação: `runs/<execução>/<id>.log`; histórico estruturado: `state.json`; "
          "reutilização: `manifest.json`.", ""]
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state-dir", type=Path, required=True)
    ap.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[3])
    ap.add_argument("--base", default="c4e5769")     # V5.2.6 no main
    ap.add_argument("--branch", default="fix/v5.2.7")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--force", action="store_true", help="não reutiliza nem retoma")
    ap.add_argument("--import-findings", type=Path)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--live-evidence", type=Path, help="diretório de uma rodada LIVE autorizada (só leitura)")
    a = ap.parse_args(argv)
    checks = build_checks()
    if a.list:
        for c in checks:
            print(f"{c.id:24} {c.category:12} {c.title}")
        return 0
    state_dir = a.state_dir.resolve()
    if str(state_dir).startswith(str((Path.home() / ".hermes").resolve())):
        print("--state-dir dentro de ~/.hermes é proibido", file=sys.stderr)
        return 2
    r = Runner(a.repo, state_dir, checks, base=a.base, branch=a.branch)
    r.live_dir = a.live_evidence.resolve() if a.live_evidence else None
    if a.import_findings:
        print(f"{r.import_findings(a.import_findings)} falha(s) importada(s)")
    r.ctx["prod_before"] = prod_snapshot()
    prog = r.execute(a.only, a.force)
    for cid in r.order:
        x = r.results.get(cid)
        if x:
            print(f"{x['state']:8} {'(reuso) ' if x.get('reused') else ''}{cid:22} {x['summary'][:150]}")
    print(f"\nESTADO FINAL: {prog['final']}\nrelatório: {state_dir / 'FINAL_REPORT.md'}")
    return 1 if prog["final"] in (FAIL, BLOCKED) else 0


if __name__ == "__main__":
    sys.exit(main())
