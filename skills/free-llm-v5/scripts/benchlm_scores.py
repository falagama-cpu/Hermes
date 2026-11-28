"""benchlm_scores.py — segunda fonte de benchmark (BenchLM.ai) para o seletor V5.

Complementa o aa_scores.py: dá nota a modelos que a Artificial Analysis não cobre e,
quando as duas fontes têm o modelo, entra na média. NÃO decide o que é free.

- Dados: download público https://benchlm.ai/data/leaderboard.json (sem chave; o /api/
  do site é bloqueado no robots.txt e não é usado). 1 download por dia (cache 24h;
  se falhar usa cache até 30 dias). Falha do BenchLM nunca bloqueia: a AA é a fonte
  obrigatória da auditoria, o BenchLM é opcional.
- Licença CC BY-NC 4.0 — atribuição: "Data from BenchLM.ai" (https://benchlm.ai).
  Uso comercial (ex.: produto para clientes) exige licença da BenchLM.
- Notas "estimated" (menos de duas famílias de fonte) pesam metade das "supported".
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aa_scores

DATA_URL = "https://benchlm.ai/data/leaderboard.json"
ATTRIBUTION = "Data from BenchLM.ai"
CACHE_TTL_S = 24 * 3600
STALE_MAX_S = 30 * 24 * 3600
# Peso do BenchLM na média com a AA, por rótulo de evidência.
EVIDENCE_WEIGHT = {"supported": 0.5, "estimated": 0.25}
# Papel do seletor -> categoria do BenchLM (intel usa o ranking geral).
CATEGORY_FOR = {"intel": None, "coding": "coding", "agentic": "agentic"}


def _fetch(timeout: int = 30) -> Dict[str, Any]:
    req = urllib.request.Request(DATA_URL, headers={"Accept": "application/json",
                                                    "User-Agent": "hermes-free-llm-v5"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = json.loads(r.read().decode())
    if not isinstance(body, dict) or not isinstance(body.get("items"), list) or not body["items"]:
        raise ValueError("leaderboard do BenchLM sem 'items'")
    return {"items": body["items"], "categories": body.get("categories") or {},
            "generatedAt": body.get("generatedAt"), "license": body.get("license")}


def load(cache_file: Path, read_only: bool = False) -> Tuple[Optional[Dict[str, Any]], str]:
    """Retorna (dados, origem). origem: 'download' | 'cache' | 'cache-velho (...)' | falha.
    read_only (R9, --dry-run): baixa se preciso, mas não grava o cache."""
    cached = None
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
    age = time.time() - cached["fetched_at"] if cached else float("inf")
    if cached and age < CACHE_TTL_S:
        return cached["data"], "cache"
    try:
        data = _fetch()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        if cached and age < STALE_MAX_S:
            return cached["data"], f"cache-velho (download falhou: {exc})"
        return None, f"BenchLM indisponível: {exc}"
    if not read_only:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps({"fetched_at": time.time(), "data": data}), encoding="utf-8")
    return data, "download"


def _index(rows: List[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], float]:
    """Chave de matching -> linha; só slug/chave canônica/nome (evita casamento frouxo)."""
    idx: Dict[str, Dict[str, Any]] = {}
    top = 0.0
    for r in rows:
        score = r.get("displayScore")
        if not isinstance(score, (int, float)):
            continue
        top = max(top, float(score))
        for f in ("slug", "canonicalModelKey", "model"):
            if isinstance(r.get(f), str):
                for v in aa_scores._variants(r[f]):
                    idx.setdefault(v, r)
    return idx, top


def build(data: Dict[str, Any]) -> Dict[str, Tuple[Dict[str, Dict[str, Any]], float]]:
    out = {"intel": _index(data["items"])}
    for role, cat in CATEGORY_FOR.items():
        if cat:
            out[role] = _index(data["categories"].get(cat) or [])
    return out


def lookup(tables: Dict[str, Tuple[Dict[str, Dict[str, Any]], float]],
           names: List[str]) -> Optional[Dict[str, Any]]:
    """Notas BenchLM normalizadas 0-100 (mesma escala do _aa) ou None."""
    idx, top = tables["intel"]
    row = next((idx[v] for raw in names if raw for v in aa_scores._variants(raw) if v in idx), None)
    if not row or not top:
        return None
    rec: Dict[str, Any] = {"intel": round(100.0 * row["displayScore"] / top, 1)}
    for role in ("coding", "agentic"):
        cidx, ctop = tables.get(role, ({}, 0.0))
        crow = next((cidx[v] for v in aa_scores._variants(row["slug"]) if v in cidx), None)
        rec[role] = round(100.0 * crow["displayScore"] / ctop, 1) if crow and ctop else rec["intel"]
    rec.update(blm_name=row.get("model"), evidence=row.get("evidenceStatus") or "estimated",
               interval90=row.get("scoreInterval90"), score=row["displayScore"])
    return rec


def merge(aa: Optional[Dict[str, Any]], blm: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Combina AA e BenchLM no formato _aa que o seletor já usa.

    Só AA -> AA; só BenchLM -> BenchLM; os dois -> média ponderada pela evidência do BenchLM.
    'sources' registra de onde veio a nota (auditoria)."""
    if not blm:
        return {**aa, "sources": ["aa"]} if aa else None
    if not aa:
        return {"intel": blm["intel"], "coding": blm["coding"], "agentic": blm["agentic"],
                "aa_name": f"BenchLM: {blm['blm_name']}", "sources": ["benchlm"],
                "benchlm": blm}
    w = EVIDENCE_WEIGHT.get(blm["evidence"], EVIDENCE_WEIGHT["estimated"])
    out = {k: round((1 - w) * aa[k] + w * blm[k], 1) for k in ("intel", "coding", "agentic")}
    out.update(aa_name=aa.get("aa_name"), sources=["aa", "benchlm"], benchlm=blm,
               aa_only={k: aa[k] for k in ("intel", "coding", "agentic")})
    return out


def annotate(models: List[Dict[str, Any]], state_dir: Path,
             read_only: bool = False) -> Dict[str, Any]:
    """Aplica o BenchLM sobre os _aa já anotados. Retorna status para log/auditoria."""
    data, origin = load(state_dir / "benchlm_cache.json", read_only=read_only)
    if not data:
        for m in models:
            if m.get("_aa"):
                m["_aa"] = merge(m["_aa"], None)
        return {"used": False, "origin": origin, "matched": 0, "added": 0}
    tables = build(data)
    matched = added = 0
    for m in models:
        names = [str(m.get("_model_id") or ""), str(m.get("name") or ""),
                 str(m.get("canonical_slug") or "")]
        blm = lookup(tables, names)
        if blm:
            matched += 1
            added += 0 if m.get("_aa") else 1
        m["_aa"] = merge(m.get("_aa"), blm)
    return {"used": matched > 0, "origin": origin, "matched": matched, "added": added,
            "generatedAt": data.get("generatedAt"), "attribution": ATTRIBUTION}
