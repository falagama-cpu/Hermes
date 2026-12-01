#!/usr/bin/env python3
"""
Hermes Agent — Free LLM Multi-Provider Selector — V5 (arquivo único)
===================================================================

V5 = infraestrutura operacional da V4 (fetchers, credenciais, warm-up, probe,
persistência, backup, histórico, confiabilidade, restart do gateway) + algoritmos
de seleção V5.1 por papel (MAIN / MOA / fallbacks). Não depende de nenhum arquivo
da V4: é autossuficiente (só precisa de aa_scores.py e nvidia_official_free.py ao
lado). Comportamento de seleção idêntico à antiga "V5 integrated" (monkey-patch da
V4), comprovado por teste de paridade.

Fontes monitoradas:
  1. OpenRouter
  2. Nous Research / Nous Portal
  3. Cloudflare Workers AI
  4. NVIDIA NIM / NVIDIA API Catalog
  5. Google AI Studio (Gemini, free tier da chave)
  6. OpenAI via login ChatGPT (provider openai-codex do Hermes, OAuth)

Objetivo:
  MAIN    -> melhor LLM geral para o Hermes
  MOA     -> LLM diferente da MAIN, privilegiando reasoning/revisão
  F1      -> fallback especializado em coding/agent/tool-use
  F2      -> fallback especializado em reasoning/analysis
  F3      -> fallback especializado em long-context/general

Regras:
  - Nunca repetir a mesma família de LLM.
  - Tentar distribuir as fontes/provedores.
  - Não colocar a mesma LLM via OpenRouter e Nous, por exemplo.
  - Fallbacks precisam ter capacidades complementares.
  - Respeitar somente modelos gratuitos/elegíveis.
  - Nunca sobrescrever o restante do config.yaml.
  - Fazer backup antes de alterar.
  - Registrar seleção e motivo no histórico.

IMPORTANTE SOBRE "FREE":
  OpenRouter e Nous expõem preço nos catálogos.
  Cloudflare Workers AI possui modelos disponíveis no plano Free, mas
  disponibilidade/limites dependem da conta.
  NVIDIA mantém uma lista de "Free Endpoint" que muda com o tempo.

  Para NVIDIA, o script usa uma allowlist configurável em:
    NVIDIA_FREE_MODELS

  Para Cloudflare, por padrão considera modelos @cf de geração de texto
  elegíveis para a cota Free da conta. Se quiser uma allowlist rígida:
    CLOUDFLARE_FREE_MODELS

Credenciais:
  OPENROUTER_API_KEY
  NOUS_API_KEY / NOUS_PORTAL_API_KEY / NOUS_TOKEN
  CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID
  NVIDIA_API_KEY
  GOOGLE_API_KEY (ou GEMINI_API_KEY)
  ChatGPT/Codex: login OAuth do Hermes (hermes auth add openai-codex), lido de
    $HERMES_HOME/auth.json; fallback: Codex CLI ($CODEX_HOME/auth.json).

Coloque em $HERMES_HOME/.env (perfil: ~/.hermes/profiles/<perfil>/.env).

Exemplos:
  HERMES_HOME=~/.hermes/profiles/<perfil> python3 hermes-free-model-selector-v5.py --dry-run
  HERMES_HOME=~/.hermes/profiles/<perfil> python3 hermes-free-model-selector-v5.py --force

Agendamento: run_model_selector_v5.py (wrapper de cron, job no_agent do Hermes).

Dependência:
  pip3 install pyyaml
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import json
import logging
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aa_scores  # noqa: E402  ranking por benchmarks da Artificial Analysis
import benchlm_scores  # noqa: E402  segunda fonte de benchmark (BenchLM.ai, CC BY-NC)

# Peso do benchmark AA no score quando o modelo tem dados na AA (0-1).
AA_WEIGHT = float(os.environ.get("HERMES_AA_WEIGHT", "0.85"))
# Modelos SEM benchmark na AA perdem estes pontos (dado medido > heurística).
AA_MISSING_PENALTY = float(os.environ.get("HERMES_AA_MISSING_PENALTY", "10"))
_AA_STATUS: Dict[str, Any] = {"used": False}
# Trava de auditoria: sem benchmark da AA atual (API ou cache < 24h) e com cobertura
# mínima do pool, a escolha não é auditável — o seletor NÃO grava config e sai com
# EXIT_AUDIT_BLOCKED (o cron entrega o alerta no failure_deliver).
AUDIT_FRESH_ORIGINS = ("api", "cache")
AUDIT_MIN_MATCHED = 5
EXIT_AUDIT_BLOCKED = 4


class AuditBlocked(RuntimeError):
    """Seleção sem dados de benchmark auditáveis; nada foi gravado."""


def audit_gate(status: Dict[str, Any]) -> Optional[str]:
    """Motivo do bloqueio, ou None se a escolha é auditável."""
    origin = str(status.get("origin") or "")
    if origin not in AUDIT_FRESH_ORIGINS:
        return f"dados da Artificial Analysis indisponíveis ou velhos (origem={origin})"
    if int(status.get("matched") or 0) < AUDIT_MIN_MATCHED:
        return (f"só {status.get('matched')}/{status.get('total')} modelos do pool com "
                f"benchmark (mínimo {AUDIT_MIN_MATCHED})")
    return None


try:
    import yaml
except ImportError:
    print("ERRO: PyYAML não instalado. Execute: pip3 install pyyaml", file=sys.stderr)
    sys.exit(1)


# =============================================================================
# PATHS / CONFIG
# =============================================================================

def _platform_default_home() -> Path:
    """Home padrão do Hermes por plataforma (igual ao hermes_constants):
    Windows = %LOCALAPPDATA%\\hermes; Linux/macOS = ~/.hermes."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "hermes"
    return Path.home() / ".hermes"


def _default_home() -> Path:
    # Instalado em <perfil>/scripts/ → o perfil dono é o diretório pai.
    owner = Path(__file__).resolve().parent.parent
    if (owner / "config.yaml").exists():
        return owner
    return _platform_default_home()


HERMES_HOME = Path(os.environ.get("HERMES_HOME") or _default_home())

CONFIG_FILE = HERMES_HOME / "config.yaml"
ENV_FILE = HERMES_HOME / ".env"

STATE_DIR = HERMES_HOME / "model-selector"
STATE_FILE = STATE_DIR / "state.json"
HISTORY_FILE = STATE_DIR / "history.jsonl"
LOG_FILE = STATE_DIR / "selector.log"
CATALOG_JSON = STATE_DIR / "catalog.json"
CATALOG_YAML = STATE_DIR / "catalog.yaml"
RELIABILITY_FILE = STATE_DIR / "reliability.json"
# Modelos que o provedor recusou por PLANO (ex.: Cloudflare 5035 "not available on
# the Workers Free plan"): não são free para esta conta.
# V5: exclusões MOMENTÂNEAS — os provedores devolvem catálogo novo a cada execução,
# então nada de quarentena de 7 dias (V4). Override: HERMES_NOT_FREE_TTL_S.
NOT_FREE_FILE = STATE_DIR / "not_free.json"
NOT_FREE_TTL_S = int(os.environ.get("HERMES_NOT_FREE_TTL_S", "0"))


def _load_not_free() -> Dict[str, Any]:
    try:
        data = json.loads(NOT_FREE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    now = time.time()
    return {k: v for k, v in data.items() if now - v.get("ts", 0) < NOT_FREE_TTL_S}


# V5.2.2 — R9: --dry-run é estritamente read-only. run() liga READ_ONLY antes de
# qualquer I/O; todo escritor de arquivo operacional consulta _writes_blocked().
READ_ONLY = False

# V5.2.2 — R1: fail-closed. Rodada sem MAIN/MOA aprovado no probe é abortada antes de
# gravar config/state/histórico e antes de qualquer restart.
EXIT_USAGE = 2
EXIT_SELECTION_ABORTED = 3
PROBE_MAX_ATTEMPTS = 8
# V5.2.5 — disjuntor por fonte: após N falhas REAIS (503, timeout, cota 429, corpo inválido...)
# na mesma rodada, a fonte inteira sai da re-seleção e o seletor passa para outros provedores.
# Reprovação por "não é free" (Google limit 0, Cloudflare 5035) não conta para o disjuntor
# nem gasta tentativa de papel — é filtro de catálogo, não falha.
SOURCE_FAIL_LIMIT = int(os.environ.get("HERMES_SOURCE_FAIL_LIMIT", "2"))
BREAKER_SOURCES = {s.strip() for s in os.environ.get("HERMES_BREAKER_SOURCES", "google").split(",") if s.strip()}
# V5.2.2 — R2: teto de leitura do corpo do probe (max_tokens=8 => resposta pequena).
PROBE_MAX_BODY = 64 * 1024


class SelectionAborted(RuntimeError):
    """Seleção não comprovada: nada é gravado, gateway não é reiniciado (exit 3)."""


def _writes_blocked(what: str) -> bool:
    """True (e não grava) quando a execução é read-only (--dry-run)."""
    if READ_ONLY:
        logging.debug("DRY-RUN read-only: %s não gravado.", what)
        return True
    return False


def mark_not_free(model: Optional[Dict[str, Any]], reason: str) -> None:
    if not model:
        return
    data = _load_not_free()
    data[model["_model_id"]] = {"reason": reason, "ts": time.time()}
    if _writes_blocked("not_free.json"):
        logging.warning("NÃO-FREE (dry-run, não persistido): %s — %s", model["_model_id"], reason)
        return
    NOT_FREE_FILE.parent.mkdir(parents=True, exist_ok=True)
    NOT_FREE_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    ttl = f"por {NOT_FREE_TTL_S // 86400} dias" if NOT_FREE_TTL_S >= 86400 else "nesta rodada"
    logging.warning("NÃO-FREE (excluído %s): %s — %s", ttl, model["_model_id"], reason)

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
NOUS_BASE_URL = os.environ.get(
    "NOUS_BASE_URL",
    "https://inference-api.nousresearch.com/v1",
)
CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4"
NVIDIA_BASE_URL = os.environ.get(
    "NVIDIA_BASE_URL",
    "https://integrate.api.nvidia.com/v1",
)

MIN_CONTEXT = int(os.environ.get("HERMES_MIN_CONTEXT", "65536"))
FALLBACK_COUNT = int(os.environ.get("HERMES_FALLBACK_COUNT", "3"))
MIN_IMPROVEMENT = float(os.environ.get("HERMES_MIN_IMPROVEMENT", "8"))

# --- Confiabilidade (persistente entre execuções) ---
# Um modelo pode ter ótimo score por habilidade/contexto mas viver dando timeout.
# O tracker reliability.json acumula EMA de latência + falhas consecutivas e:
#   (a) PULA modelos com >= REL_DEAD_FAILS falhas seguidas (quarentena)
#   (b) PENALIZA o score por latência alta e por falhas recentes
# Zera a contagem de falhas quando o modelo volta a responder 200/429.
REL_DEAD_FAILS = int(os.environ.get("HERMES_REL_DEAD_FAILS", "3"))
REL_LAT_SOFT_MS = float(os.environ.get("HERMES_REL_LAT_SOFT_MS", "8000"))   # acima disto começa a penalizar
REL_LAT_HARD_MS = float(os.environ.get("HERMES_REL_LAT_HARD_MS", "45000"))  # latência "ruim" de referência
REL_LAT_MAX_PENALTY = float(os.environ.get("HERMES_REL_LAT_MAX_PENALTY", "25"))  # pts de score máx. descontados
REL_FAIL_PENALTY = float(os.environ.get("HERMES_REL_FAIL_PENALTY", "12"))   # pts por falha recente (×fails, teto 2)
REL_EMA_ALPHA = 0.5   # peso da amostra nova na média móvel de latência

# Distribuição desejada de infraestrutura.
# O score de diversidade usa esta preferência, mas nunca força um provider
# que não tenha um modelo elegível.
SOURCE_ORDER = [
    "openrouter",
    "nous",
    "cloudflare",
    "nvidia",
    "google",
    "openai-codex",
]

SOURCE_BONUS = {
    "openrouter": 0.0,
    "nous": 2.0,
    "cloudflare": 3.0,
    "nvidia": 3.0,
    "google": 0.0,
    "openai-codex": 0.0,
}


# =============================================================================
# NVIDIA FREE ALLOWLIST
# =============================================================================
#
# A lista oficial de "Free Endpoint" do build.nvidia.com muda.
# O script permite substituir totalmente a lista com:
#
# NVIDIA_FREE_MODELS="model/a,model/b,model/c"
#
# Estes nomes correspondem aos modelos que aparecem como Free Endpoint na
# página pública da NVIDIA no momento em que este script foi criado.
#
# Se o endpoint retornar o mesmo modelo com outra grafia, a comparação usa
# normalização e também aceita o ID exato retornado pela API.
#

DEFAULT_NVIDIA_FREE_MODELS = {
    "deepseek-ai/deepseek-v4.1-flash",
    "deepseek/deepseek-v4.1-flash",

    "z-ai/glm-5-3",
    "z-ai/glm-5-3-flash",

    "moonshotai/kimi-k3",

    "nvidia/nemotron-3.5-lightning-30b-a3b",
    "nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/nemotron-3-super-120b-a12b",

    "meta/muse-glimmer-30b",
    "meta/llama-3.2-11b-vision-instruct",

    "google/diffusiongemma-26b-a4b-it",
    "google/gemma-4-31b-it",

    "openai/gpt-oss-20b",

    "mistralai/mistral-nemotron",

    "poolside/laguna-xs-2.1",

    "nvidia/ising-calibration-1.5-31b",
    "nvidia/riva-translate-4b-instruct-v2",
    "nvidia/nemotron-voicechat",
}


# =============================================================================
# ENRIQUECIMENTO DE METADADOS ESPARSOS
# =============================================================================
#
# PROBLEMA: o /models da NVIDIA NIM (e o catálogo da Cloudflare) NÃO retornam
# description nem context_length. Sem isso, o scoring por keyword/contexto deixa
# TODO modelo NVIDIA no piso (coding=45, long=30) e a NVIDIA nunca é escolhida —
# viés de METADADOS, não de qualidade. nemotron-ultra-550b perderia de um 2.6b.
#
# SOLUÇÃO: inferir capability-tags e contexto por substring do ID (geral, cobre
# modelos novos da descoberta dinâmica). As tags viram texto no _blob, que o
# scorer de capacidades já lê. Contexto estimado alimenta o score long_context.

# (substring no id, contexto_estimado, [tags de capacidade])
MODEL_ID_HINTS = [
    # NVIDIA / famílias grandes de raciocínio-agente
    ("nemotron-3-ultra", 1_000_000, ["reasoning", "agent", "tool use", "coding"]),
    ("nemotron-3-super", 1_000_000, ["reasoning", "agent", "tool use", "coding"]),
    ("nemotron-3.5-lightning", 1_000_000, ["reasoning", "agent", "tool use"]),
    ("nemotron", 128_000, ["reasoning", "agent", "tool use"]),
    ("kimi-k", 256_000, ["reasoning", "agent", "tool use", "coding"]),
    ("deepseek-v4", 128_000, ["reasoning", "coding", "agent", "tool use"]),
    ("deepseek-r", 128_000, ["reasoning", "thinking", "math"]),
    ("deepseek", 128_000, ["reasoning", "coding"]),
    ("glm-5", 128_000, ["reasoning", "agent", "tool use", "coding"]),
    ("glm-", 128_000, ["reasoning", "coding"]),
    ("muse-glimmer", 128_000, ["reasoning", "agent"]),
    ("gpt-oss", 128_000, ["reasoning", "agent", "tool use", "coding"]),
    ("gemma-4", 128_000, ["instruct", "chat", "reasoning"]),
    ("gemma", 64_000, ["instruct", "chat"]),
    ("llama-3.3", 128_000, ["instruct", "agent", "tool use"]),
    ("llama-3.2", 128_000, ["instruct", "chat"]),
    ("llama", 128_000, ["instruct", "chat"]),
    ("mistral-nemotron", 128_000, ["reasoning", "agent", "tool use"]),
    ("mistral", 128_000, ["instruct", "coding"]),
    ("qwen3-coder", 256_000, ["coding", "agent", "tool use"]),
    ("qwen3", 128_000, ["reasoning", "coding", "agent"]),
    ("qwen", 128_000, ["instruct", "coding"]),
    ("laguna", 256_000, ["coding", "agent", "tool use", "reasoning"]),
    ("longcat", 1_000_000, ["reasoning", "agent", "tool use", "long-horizon"]),
    ("coder", 128_000, ["coding", "agent", "tool use"]),
    ("code", 128_000, ["coding"]),
]


def infer_sparse_metadata(model_id_value: str) -> tuple[int, list[str]]:
    """Retorna (context_estimado, tags) por substring do ID, p/ fontes sem
    description/context (NVIDIA NIM, Cloudflare). (0, []) se nada casar."""
    low = model_id_value.lower()
    for frag, ctx, tags in MODEL_ID_HINTS:
        if frag in low:
            return ctx, tags
    return 0, []


# =============================================================================
# BLOQUEIOS
# =============================================================================

BLOCK_TERMS = (
    "embedding",
    "embed",
    "rerank",
    "reranking",
    "moderation",
    "content-safety",
    "guard",
    "safety-classifier",
    "whisper",
    "text-to-speech",
    "tts",
    "speech-to-text",
    "asr",
    "translation",
    "translate",
    "image-generation",
    "image generation",
    "text-to-image",
    "image-to-image",
    "video",
    "audio-only",
)

TEXT_GENERATION_TERMS = (
    "chat",
    "instruct",
    "instruction",
    "text generation",
    "text-to-text",
    "reasoning",
    "coding",
    "coder",
    "agent",
    "large language",
    "llm",
)


# =============================================================================
# LOG
# =============================================================================

def setup_logging(verbose: bool) -> None:
    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if not READ_ONLY:  # R9: dry-run não anexa ao selector.log
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        handlers.insert(0, logging.FileHandler(LOG_FILE, encoding="utf-8"))

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=handlers,
    )


# =============================================================================
# .ENV
# =============================================================================

def load_dotenv(path: Path) -> None:
    if not path.exists():
        return

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()

        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in ('"', "'")
        ):
            value = value[1:-1]

        if key and key not in os.environ:
            os.environ[key] = value


def env_first(*names: str) -> Optional[str]:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


# =============================================================================
# HTTP
# =============================================================================

def http_json(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 40,
    max_retries: int = 4,
    base_delay: float = 2.0,
) -> Any:
    """GET JSON com retry e backoff exponencial + jitter em erros transitórios.

    Retenta 429 (rate limit) e 5xx (500/502/503/504) e falhas de rede/timeout:
    delay = base_delay * 2**tentativa + ruído aleatório [0,1) — o jitter pulveriza
    acessos concorrentes (4 fontes sondando em paralelo não ressincronizam no retry).
    HTTPError não-transitório (4xx exceto 429) sobe na hora, sem retry.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        request = urllib.request.Request(url, headers=headers or {}, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < max_retries:
                delay = base_delay * (2 ** attempt) + random.uniform(0, 1)
                logging.warning(
                    "HTTP %s em %s — backoff %.1fs (tentativa %d/%d)",
                    exc.code, url, delay, attempt + 1, max_retries,
                )
                time.sleep(delay)
                last_exc = exc
                continue
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} em {url}: {body[:500]}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < max_retries:
                delay = base_delay * (2 ** attempt) + random.uniform(0, 1)
                logging.warning(
                    "Falha de rede/timeout em %s — backoff %.1fs (tentativa %d/%d)",
                    url, delay, attempt + 1, max_retries,
                )
                time.sleep(delay)
                last_exc = exc
                continue
            raise RuntimeError(f"Falha de rede em {url}: {exc}") from exc

    # Esgotou as tentativas em erro transitório.
    raise RuntimeError(f"Falha definitiva em {url}: {last_exc}")


# =============================================================================
# NORMALIZAÇÃO
# =============================================================================

def normalize(value: Any) -> str:
    text = str(value or "").strip().lower()

    text = text.replace("_", "-")
    text = re.sub(r":free$", "", text)
    text = re.sub(r"\(free\)", "", text)
    text = re.sub(r"\bfree endpoint\b", "", text)
    text = re.sub(r"\bfree\b", "", text)
    text = re.sub(r"\bpreview\b", "", text)
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"-+", "-", text)
    text = re.sub(r"/+", "/", text)

    return text.strip("-/")


def model_id(model: Dict[str, Any]) -> str:
    return str(
        model.get("id")
        or model.get("model")
        or model.get("name")
        or ""
    ).strip()


def model_name(model: Dict[str, Any]) -> str:
    return str(
        model.get("name")
        or model.get("id")
        or model.get("model")
        or ""
    ).strip()


def description(model: Dict[str, Any]) -> str:
    return str(
        model.get("description")
        or model.get("summary")
        or ""
    ).strip()


def context_length(model: Dict[str, Any]) -> int:
    for key in (
        "context_length",
        "context_window",
        "max_context_length",
        "max_model_len",
    ):
        value = model.get(key)

        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                pass

    return 0


def pricing_zero(model: Dict[str, Any]) -> bool:
    pricing = model.get("pricing") or {}

    prompt = pricing.get("prompt")
    completion = pricing.get("completion")

    try:
        if prompt is not None and completion is not None:
            return (
                float(prompt) == 0
                and float(completion) == 0
            )
    except (TypeError, ValueError):
        pass

    # Alguns catálogos retornam string "0".
    for key in ("input", "output", "input_cost", "output_cost"):
        if key in pricing:
            try:
                if float(pricing[key]) != 0:
                    return False
            except (TypeError, ValueError):
                pass

    return False


def canonical_family(value: Any) -> str:
    """Forma canônica de uma família para comparar ENTRE provedores (V5.2).

    O canonical_slug do OpenRouter carrega a data da versão
    ("nvidia/nemotron-3-ultra-550b-a55b-20260604") e o Cloudflare prefixa "@cf/";
    sem isso a mesma LLM via OpenRouter e via NVIDIA virava duas famílias e podia
    ocupar dois papéis (auditoria A9)."""
    text = normalize(value)
    text = re.sub(r"^@cf/", "", text)
    text = re.sub(r"-20\d{6}$", "", text)
    return text


def family_key(model: Dict[str, Any]) -> str:
    """Chave canônica da família (V5.2): ver canonical_family()."""
    return canonical_family(_family_key_raw(model))


def _family_key_raw(model: Dict[str, Any]) -> str:
    """
    Chave da família da LLM.

    A prioridade é:
      1. canonical_slug/root
      2. model ID normalizado
      3. nome normalizado

    Provider/rota NÃO entra na chave.

    Exemplos que devem colidir:
      openrouter: qwen/qwen3-coder:free
      nous:       qwen/qwen3-coder:free
      nvidia:     qwen/qwen3-coder

    Se a API fornecer canonical_slug/root, ele tem precedência.
    """

    for key in (
        "canonical_slug",
        "canonical_id",
        "root",
    ):
        value = model.get(key)

        if value:
            normalized = normalize(value)

            if normalized:
                return normalized

    mid = normalize(model_id(model))
    name = normalize(model_name(model))

    # Remove prefixos típicos de publisher/provider quando possível.
    if ":" in name:
        name = name.split(":", 1)[-1].strip("-")

    # Para IDs provider/model, usa o caminho inteiro por padrão.
    # Só retiramos :free/preview na normalização.
    if mid:
        return mid

    return name


# =============================================================================
# REPRESENTAÇÃO INTERNA
# =============================================================================

def enrich(
    model: Dict[str, Any],
    source: str,
    provider: Optional[str] = None,
) -> Dict[str, Any]:

    item = copy.deepcopy(model)

    mid = model_id(model)
    item["_source"] = source
    item["_provider"] = provider or source
    item["_model_id"] = mid
    item["_family"] = family_key(model)

    ctx = context_length(model)

    # Fontes com metadados esparsos (NVIDIA NIM, Cloudflare) não trazem contexto
    # nem description: inferimos por substring do ID para não penalizar modelos
    # fortes (nemotron-ultra-550b etc.) que ficariam no piso do scorer.
    inferred_ctx, inferred_tags = infer_sparse_metadata(mid)
    if ctx <= 0 and inferred_ctx > 0:
        ctx = inferred_ctx

    item["_context"] = ctx

    item["_blob"] = " ".join(
        [
            mid,
            model_name(model),
            description(model),
            str(model.get("architecture") or ""),
            str(model.get("supported_parameters") or ""),
            str(model.get("capabilities") or ""),
            str(model.get("tasks") or ""),
            " ".join(inferred_tags),  # tags inferidas alimentam o scorer
        ]
    ).lower()

    item["_caps"] = capabilities(item)

    return item


# =============================================================================
# CAPACIDADES
# =============================================================================

def has_any(text: str, terms: Iterable[str]) -> bool:
    return any(term in text for term in terms)


def capabilities(model: Dict[str, Any]) -> Dict[str, float]:
    text = model.get("_blob") or ""

    coding = 45.0
    reasoning = 45.0
    agentic = 40.0
    tools = 40.0
    long_context = 30.0
    general = 50.0
    multimodal = 0.0

    if has_any(text, (
        "coder",
        "coding",
        "code",
        "programming",
        "software engineering",
        "developer",
        "swe",
        "terminal",
        "repository",
    )):
        coding += 28

    if has_any(text, (
        "reasoning",
        "reasoner",
        "thinking",
        "think",
        "math",
        "logic",
        "problem solving",
        "analysis",
        "planning",
    )):
        reasoning += 28

    if has_any(text, (
        "agent",
        "agentic",
        "tool use",
        "tool-use",
        "function calling",
        "function-call",
        "computer use",
        "long-horizon",
    )):
        agentic += 30
        tools += 22

    supported = str(
        model.get("supported_parameters") or ""
    ).lower()

    if has_any(supported, (
        "tools",
        "tool_choice",
        "parallel_tool_calls",
    )):
        tools += 20
        agentic += 12

    ctx = int(model.get("_context") or 0)

    if ctx >= 1_000_000:
        long_context += 50
    elif ctx >= 500_000:
        long_context += 40
    elif ctx >= 262_000:
        long_context += 32
    elif ctx >= 200_000:
        long_context += 27
    elif ctx >= 128_000:
        long_context += 20
    elif ctx >= 64_000:
        long_context += 12

    if has_any(text, (
        "instruct",
        "instruction",
        "chat",
        "assistant",
        "general purpose",
    )):
        general += 15

    if has_any(text, (
        "multimodal",
        "vision",
        "image-to-text",
        "visual",
        "vlm",
    )):
        multimodal += 50

    return {
        "coding": min(coding, 100),
        "reasoning": min(reasoning, 100),
        "agentic": min(agentic, 100),
        "tools": min(tools, 100),
        "long_context": min(long_context, 100),
        "general": min(general, 100),
        "multimodal": min(multimodal, 100),
    }


def _score_role_raw(model: Dict[str, Any], role: str) -> float:
    caps = model["_caps"]

    if role == "main":
        return (
            caps["coding"] * 0.28
            + caps["agentic"] * 0.24
            + caps["reasoning"] * 0.20
            + caps["tools"] * 0.16
            + caps["long_context"] * 0.07
            + caps["general"] * 0.05
        )

    if role == "moa":
        return (
            caps["reasoning"] * 0.44
            + caps["coding"] * 0.14
            + caps["agentic"] * 0.15
            + caps["tools"] * 0.10
            + caps["long_context"] * 0.12
            + caps["general"] * 0.05
        )

    if role == "coding":
        return (
            caps["coding"] * 0.43
            + caps["agentic"] * 0.24
            + caps["tools"] * 0.20
            + caps["reasoning"] * 0.08
            + caps["general"] * 0.05
        )

    if role == "reasoning":
        return (
            caps["reasoning"] * 0.52
            + caps["coding"] * 0.13
            + caps["agentic"] * 0.10
            + caps["tools"] * 0.08
            + caps["long_context"] * 0.12
            + caps["general"] * 0.05
        )

    if role == "long_context":
        return (
            caps["long_context"] * 0.45
            + caps["general"] * 0.20
            + caps["reasoning"] * 0.15
            + caps["coding"] * 0.08
            + caps["agentic"] * 0.07
            + caps["tools"] * 0.05
        )

    return (
        caps["general"] * 0.30
        + caps["coding"] * 0.20
        + caps["reasoning"] * 0.20
        + caps["agentic"] * 0.15
        + caps["tools"] * 0.10
        + caps["long_context"] * 0.05
    )


# Tracker de confiabilidade ativo durante a seleção (setado no run()). O score
# final = score por habilidade/contexto MENOS a penalidade por latência/falhas.
# Flag global para evitar múltiplos avisos de referências vazias na mesma rodada
_MOA_REFS_WARNED: bool = False


def warn_empty_moa_references(count: int) -> None:
    """Emite aviso quando poucos ou nenhum reference model foi encontrado.

    Apenas avisa uma vez por rodada (flag _MOA_REFS_WARNED).
    """
    global _MOA_REFS_WARNED
    if _MOA_REFS_WARNED:
        return
    if count < MOA_REFERENCE_COUNT:
        logging.warning(
            "MoA: apenas %d/%d reference models encontrados "
            "(pool insuficiente após MAIN/MOA/fallbacks)."
            " Considere aumentar MOA_REFERENCE_COUNT ou verificar fontes adicionais.",
            count, MOA_REFERENCE_COUNT
        )
    _MOA_REFS_WARNED = True


_REL: Dict[str, Any] = {}


def score_role(model: Dict[str, Any], role: str) -> float:
    """Score do papel JÁ descontada a penalidade de confiabilidade (latência alta
    / falhas recentes). Com dados da Artificial Analysis o score é majoritariamente
    o benchmark medido (AA_WEIGHT); a heurística por palavras-chave só completa.
    Se a AA está ativa e o modelo não tem benchmark, perde AA_MISSING_PENALTY."""
    base = _score_role_raw(model, role)
    aa = model.get("_aa")
    if aa:
        aa_val = aa_scores.role_score(aa, role, model["_caps"]["long_context"])
        base = AA_WEIGHT * aa_val + (1 - AA_WEIGHT) * base
    elif _AA_STATUS.get("used"):
        base -= AA_MISSING_PENALTY
    return base - reliability_penalty(_REL, model)


# =============================================================================
# FILTROS
# =============================================================================

def blocked(model: Dict[str, Any]) -> bool:
    text = model.get("_blob") or ""

    return has_any(text, BLOCK_TERMS)


def is_text_model(model: Dict[str, Any]) -> bool:
    text = model.get("_blob") or ""

    if has_any(text, TEXT_GENERATION_TERMS):
        return True

    # OpenAI-compatible model catalogs frequentemente não têm task metadata.
    # Para modelos cujo ID não sugere outra modalidade, permitimos.
    return True


def valid_context(model: Dict[str, Any]) -> bool:
    ctx = int(model.get("_context") or 0)

    # Se o provider não informar contexto, não eliminamos automaticamente.
    return ctx == 0 or ctx >= MIN_CONTEXT


def base_eligible(model: Dict[str, Any]) -> bool:
    return (
        bool(model.get("_model_id"))
        and not blocked(model)
        and is_text_model(model)
        and valid_context(model)
    )


# =============================================================================
# OPENROUTER
# =============================================================================

def fetch_openrouter() -> List[Dict[str, Any]]:
    key = env_first("OPENROUTER_API_KEY")

    if not key:
        logging.warning("OpenRouter: OPENROUTER_API_KEY ausente.")
        return []

    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": "Hermes-Free-MultiProvider-Selector/4.0",
    }

    try:
        payload = http_json(
            OPENROUTER_MODELS_URL,
            headers=headers,
        )
    except Exception as exc:
        logging.warning("OpenRouter indisponível: %s", exc)
        return []

    raw_models = payload.get("data", [])

    result = []

    for raw in raw_models:
        item = enrich(raw, "openrouter")

        if not pricing_zero(raw) and ":free" not in model_id(raw).lower():
            continue

        if base_eligible(item):
            result.append(item)

    logging.info(
        "OpenRouter: %d modelos Free elegíveis.",
        len(result),
    )

    return result


# =============================================================================
# NOUS RESEARCH
# =============================================================================

def fetch_nous() -> List[Dict[str, Any]]:
    key = env_first(
        "NOUS_API_KEY",
        "NOUS_PORTAL_API_KEY",
        "NOUS_TOKEN",
    )

    headers = {
        "Accept": "application/json",
        "User-Agent": "Hermes-Free-MultiProvider-Selector/4.0",
    }

    # /models é público, mas sem chave os modelos não respondem no probe/runtime:
    # listá-los só gera seleções que falham ("sem credencial").
    if not key:
        logging.warning("Nous: NOUS_API_KEY ausente — fonte ignorada.")
        return []
    headers["Authorization"] = f"Bearer {key}"

    url = NOUS_BASE_URL.rstrip("/") + "/models"

    try:
        payload = http_json(
            url,
            headers=headers,
        )
    except Exception as exc:
        logging.warning("Nous indisponível: %s", exc)
        return []

    raw_models = payload.get("data", [])

    if not isinstance(raw_models, list):
        logging.warning("Nous: resposta /models inesperada.")
        return []

    result = []

    for raw in raw_models:
        item = enrich(raw, "nous")

        # Nous pode publicar :free ou pricing=0.
        if not pricing_zero(raw) and ":free" not in model_id(raw).lower():
            continue

        if base_eligible(item):
            result.append(item)

    logging.info(
        "Nous Research: %d modelos Free elegíveis.",
        len(result),
    )

    return result


# =============================================================================
# CLOUDFLARE WORKERS AI
# =============================================================================

def parse_csv(value: Optional[str]) -> Set[str]:
    if not value:
        return set()

    return {
        normalize(part)
        for part in value.split(",")
        if normalize(part)
    }


def fetch_cloudflare() -> List[Dict[str, Any]]:
    token = env_first("CLOUDFLARE_API_TOKEN")
    account = env_first("CLOUDFLARE_ACCOUNT_ID")

    if not token or not account:
        logging.warning(
            "Cloudflare: CLOUDFLARE_API_TOKEN ou "
            "CLOUDFLARE_ACCOUNT_ID ausente."
        )
        return []

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "Hermes-Free-MultiProvider-Selector/4.0",
    }

    allowlist = parse_csv(
        os.environ.get("CLOUDFLARE_FREE_MODELS")
    )

    all_models: List[Dict[str, Any]] = []

    # API paginada.
    page = 1

    while page <= 20:
        query = urllib.parse.urlencode(
            {
                "page": page,
                "per_page": 100,
                "hide_experimental": "true",
            }
        )

        url = (
            f"{CLOUDFLARE_API_BASE}/accounts/"
            f"{urllib.parse.quote(account, safe='')}/ai/models/search"
            f"?{query}"
        )

        try:
            payload = http_json(
                url,
                headers=headers,
            )
        except Exception as exc:
            logging.warning(
                "Cloudflare: falha ao consultar catálogo: %s",
                exc,
            )
            break

        result_page = payload.get("result", [])

        if not isinstance(result_page, list) or not result_page:
            break

        all_models.extend(result_page)

        if len(result_page) < 100:
            break

        page += 1

    result = []

    for raw in all_models:
        # Cloudflare usa IDs como @cf/meta/llama...
        mid = str(
            raw.get("name")
            or raw.get("id")
            or ""
        )

        task_text = " ".join(
            [
                mid,
                str(raw.get("description") or ""),
                str(raw.get("task") or ""),
                str(raw.get("task_name") or ""),
                str(raw.get("type") or ""),
            ]
        ).lower()

        # Workers AI hosted models usam @cf/.
        if not mid.startswith("@cf/"):
            continue

        # Se o usuário especificou allowlist, ela manda.
        normalized_id = normalize(mid)

        if allowlist and normalized_id not in allowlist:
            continue

        # Não incluir modalidades que não servem ao Hermes.
        if has_any(task_text, BLOCK_TERMS):
            continue

        # Preferimos modelos que tenham algum indício textual de geração.
        # Se o catálogo não informar task, deixamos passar.
        if (
            not has_any(task_text, TEXT_GENERATION_TERMS)
            and raw.get("task")
        ):
            continue

        raw_copy = copy.deepcopy(raw)
        raw_copy["id"] = mid

        item = enrich(
            raw_copy,
            "cloudflare",
            provider="custom:cloudflare-free",
        )

        if base_eligible(item):
            result.append(item)

    logging.info(
        "Cloudflare Workers AI: %d modelos elegíveis.",
        len(result),
    )

    return result


# =============================================================================
# NVIDIA NIM
# =============================================================================

# Cache do probe de descoberta: {id: {"status", "ts", "last_ok"}}.
NVIDIA_PROBE_FILE = STATE_DIR / "nvidia_free_probe.json"
NVIDIA_PROBE_OK_TTL_S = 24 * 3600          # 200/429 recente → não re-sonda
NVIDIA_PROBE_DEAD_TTL_S = 7 * 24 * 3600    # 4xx permanente → pula por 7 dias
NVIDIA_PROBE_GRACE_S = 7 * 24 * 3600       # transiente mantém quem foi OK há < 7d
NVIDIA_PROBE_TIMEOUT = int(os.environ.get("HERMES_NVIDIA_PROBE_TIMEOUT", "20"))
NVIDIA_PROBE_WORKERS = int(os.environ.get("HERMES_NVIDIA_PROBE_WORKERS", "10"))
_NVIDIA_PERMANENT = {400, 401, 402, 403, 404, 410, 422}


def _nvidia_probe_one(key: str, mid: str) -> int:
    """POST /chat/completions mínimo. Retorna HTTP status (0 = rede/timeout)."""
    body = json.dumps({
        "model": mid,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
    }).encode("utf-8")
    req = urllib.request.Request(
        NVIDIA_BASE_URL.rstrip("/") + "/chat/completions",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "Hermes-Free-MultiProvider-Selector/4.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=NVIDIA_PROBE_TIMEOUT) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except Exception:
        return 0


def nvidia_discover_free(raw_models: List[Dict[str, Any]], key: str) -> Set[str]:
    """Sonda TODO o catálogo /models da NVIDIA e devolve os IDs normalizados
    que respondem como Free Endpoint (200/429). Sem allowlist: modelos novos
    entram sozinhos; os que saem do free tier (404) caem sozinhos.

    - pré-filtro barato por BLOCK_TERMS no ID (guard/safety/video/tts...)
    - cache em nvidia_free_probe.json: OK < 24h e 4xx < 7d não re-sondam
    - transiente (timeout/5xx): mantém se teve OK nos últimos 7 dias ou se
      está na seed DEFAULT_NVIDIA_FREE_MODELS (o probe pré-gravação re-valida)
    """
    from concurrent.futures import ThreadPoolExecutor

    try:
        cache = json.loads(NVIDIA_PROBE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}

    seed = {normalize(x) for x in DEFAULT_NVIDIA_FREE_MODELS}
    now = time.time()

    ids = sorted({
        model_id(r) for r in raw_models
        if model_id(r) and not has_any(model_id(r).lower(), BLOCK_TERMS)
    })

    to_probe: List[str] = []
    for mid in ids:
        e = cache.get(mid) or {}
        age = now - float(e.get("ts") or 0)
        st = e.get("status")
        if st in (200, 429) and age < NVIDIA_PROBE_OK_TTL_S:
            continue
        if st in _NVIDIA_PERMANENT and age < NVIDIA_PROBE_DEAD_TTL_S:
            continue
        to_probe.append(mid)

    if to_probe:
        with ThreadPoolExecutor(max_workers=max(1, NVIDIA_PROBE_WORKERS)) as ex:
            statuses = list(ex.map(lambda m: _nvidia_probe_one(key, m), to_probe))
        for mid, st in zip(to_probe, statuses):
            e = cache.setdefault(mid, {})
            e["status"] = st
            e["ts"] = now
            if st in (200, 429):
                e["last_ok"] = now

    # Remove do cache IDs que sumiram do /models.
    cache = {k: v for k, v in cache.items() if k in ids}

    free: Set[str] = set()
    transient_kept: List[str] = []
    for mid in ids:
        e = cache.get(mid) or {}
        st = e.get("status")
        norm = normalize(mid)
        if st in (200, 429):
            free.add(norm)
        elif st not in _NVIDIA_PERMANENT:
            recent_ok = now - float(e.get("last_ok") or 0) < NVIDIA_PROBE_GRACE_S
            if recent_ok or norm in seed:
                free.add(norm)
                transient_kept.append(mid)

    try:
        if not _writes_blocked("nvidia_free_probe.json"):
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            NVIDIA_PROBE_FILE.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    except OSError:
        pass

    new_vs_seed = sorted(m for m in ids if normalize(m) in free and normalize(m) not in seed)
    logging.info(
        "NVIDIA discovery: %d IDs no /models, %d sondados agora, %d free "
        "(%d transientes mantidos); fora da seed: %s",
        len(ids), len(to_probe), len(free), len(transient_kept),
        ", ".join(new_vs_seed) or "-",
    )
    return free


# =============================================================================
# NVIDIA NIM — CLASSIFICADOR DE GRATUIDADE BASEADO NO CATÁLOGO OFICIAL (C3.9)
# =============================================================================
# REGRA C3.9: a gratuidade NVIDIA vem EXCLUSIVAMENTE do badge oficial
# "Free Endpoint" em build.nvidia.com/models. HTTP 200/429 no probe é sinal
# de DISPONIBILIDADE, nunca de preço. Um modelo só entra no pool se:
#   (a) tem badge oficial "Free Endpoint"  -> fonte autoritativa de gratuidade
#   (b) é conversacional (text_chat)        -> embeddings/rerank/parse fora
#   (c) tem ID técnico confirmado no /models-> nunca inventar identificador
# A disponibilidade continua sendo medida pelo probe, separadamente.
#
# O módulo C3.9 (nvidia_official_free.py) é standalone: sem rede no import,
# sem side-effects. Este wrapper só busca o HTML do catálogo, cacheia por
# 24h e cruza com o /models da API.
#
# Fallback: se o catálogo oficial estiver inacessível, mantemos o allowlist
# anterior em vez de esvaziar o pool — perder modelos bons é pior do que
# manter um modelo sem badge por mais um ciclo (o badge é revalidado 1x/dia).
NVIDIA_OFFICIAL_CATALOG_URL = "https://build.nvidia.com/models?pageSize=500"
NVIDIA_OFFICIAL_CATALOG_TTL_S = 24 * 3600
NVIDIA_OFFICIAL_CATALOG_FILE = STATE_DIR / "nvidia_official_catalog.json"
NVIDIA_OFFICIAL_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _fetch_official_catalog_html() -> str:
    """Baixa o HTML do catálogo oficial NVIDIA (build.nvidia.com/models)."""
    req = urllib.request.Request(
        NVIDIA_OFFICIAL_CATALOG_URL,
        headers={
            "User-Agent": NVIDIA_OFFICIAL_UA,
            "Accept": "text/html,application/xhtml+xml",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=40) as resp:
        return resp.read().decode("utf-8", "replace")


def _get_official_free_ids(raw_models: List[Dict[str, Any]]) -> Optional[Set[str]]:
    """IDs normalizados com badge oficial 'Free Endpoint' + chat + ID confirmado.

    Retorna o conjunto de IDs normalizados (mesmo normalize() do seletor) que
    o catálogo oficial NVIDIA declara como Free Endpoint conversacional E que
    foram confirmados no /models da API.

    Convenção de retorno (C3.9 — nunca inventar, nunca rebaixar por falha):
      - Set[str]  -> veredito DEFINITIVO do catálogo oficial (pode ser vazio)
      - None      -> badge NÃO pôde ser validado (módulo ausente, rede ou
                     catálogo indisponível). O chamador mantém o allowlist
                     anterior em vez de esvaziar o pool: uma falha de
                     verificação não é prova de que o modelo deixou de ser
                     gratuito, e perder o MAIN por indisponibilidade do
                     catálogo seria pior que manter um modelo sem badge por
                     mais um ciclo (o badge é revalidado 1x/dia).
    """
    try:
        import nvidia_official_free as nvf
    except ImportError:
        logging.warning(
            "NVIDIA: módulo nvidia_official_free.py ausente — badge oficial "
            "não validado neste ciclo (allowlist mantida por probe)."
        )
        return None

    api_ids = [model_id(r) for r in raw_models if model_id(r)]

    cards = None
    try:
        cache = json.loads(NVIDIA_OFFICIAL_CATALOG_FILE.read_text(encoding="utf-8"))
        age = time.time() - float(cache.get("fetched_at") or 0)
        if age < NVIDIA_OFFICIAL_CATALOG_TTL_S:
            cards = cache.get("cards")
            logging.info(
                "NVIDIA: catálogo oficial do cache (%.1fh, %d cards Free).",
                age / 3600.0, len(cards or []),
            )
    except (OSError, ValueError):
        cache = {}

    if not cards:
        try:
            html = _fetch_official_catalog_html()
            cards = nvf.parse_official_catalog(html)
            if not cards:
                raise RuntimeError("catálogo oficial sem cards 'Free Endpoint'")
            try:
                if not _writes_blocked("nvidia_official_catalog.json"):
                    STATE_DIR.mkdir(parents=True, exist_ok=True)
                    NVIDIA_OFFICIAL_CATALOG_FILE.write_text(json.dumps({
                        "fetched_at": time.time(),
                        "cards": cards,
                    }, indent=1), encoding="utf-8")
            except OSError:
                pass
            logging.info(
                "NVIDIA: catálogo oficial baixado — %d cards 'Free Endpoint'.",
                len(cards),
            )
        except Exception as exc:
            logging.warning(
                "NVIDIA: catálogo oficial indisponível (%s) — badge não "
                "revalidado neste ciclo; allowlist mantida por probe.",
                exc,
            )
            return None

    entries = nvf.build_entries(cards, api_ids, md_pages=None, probe_status=None)
    official = {normalize(x) for x in nvf.eligible_ids(entries)}
    logging.info(
        "NVIDIA: badge oficial '%s' -> %d IDs elegíveis (de %d cards Free).",
        "Free Endpoint", len(official), len(cards),
    )
    return official


def fetch_nvidia() -> List[Dict[str, Any]]:
    key = env_first("NVIDIA_API_KEY")

    if not key:
        logging.warning("NVIDIA: NVIDIA_API_KEY ausente.")
        return []

    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": "Hermes-Free-MultiProvider-Selector/4.0",
    }

    url = NVIDIA_BASE_URL.rstrip("/") + "/models"

    try:
        payload = http_json(
            url,
            headers=headers,
        )
    except Exception as exc:
        logging.warning("NVIDIA NIM indisponível: %s", exc)
        return []

    raw_models = payload.get("data", [])

    if not isinstance(raw_models, list):
        logging.warning("NVIDIA: resposta /models inesperada.")
        return []

    configured_allowlist = parse_csv(
        os.environ.get("NVIDIA_FREE_MODELS")
    )

    # Descoberta dinâmica (padrão): TODO o /models é sondado e entra quem
    # responde como Free Endpoint. NVIDIA_FREE_MODELS (env) = allowlist rígida;
    # HERMES_NVIDIA_DISCOVERY=0 volta ao comportamento antigo (só a seed).
    discovery = (
        not configured_allowlist
        and os.environ.get("HERMES_NVIDIA_DISCOVERY", "1") != "0"
    )

    if discovery:
        # C3.9 — gratuidade vem do badge oficial "Free Endpoint" do catálogo
        # NVIDIA; o probe mede DISPONIBILIDADE. Interseção: o modelo entra
        # apenas se (a) tem badge Free Endpoint oficial E (b) responde ao
        # probe. Resolve o bug em que HTTP 200 isolado adicionava modelos
        # sem gratuidade comprovada (ex.: nvidia/nemotron-parse-2.0, que só
        # tem badge "Downloadable").
        allowed_by_probe = nvidia_discover_free(raw_models, key)
        allowed_by_badge = _get_official_free_ids(raw_models)
        if allowed_by_badge is None:
            # Badge não validado neste ciclo (rede/módulo): mantém o probe.
            # Falha de verificação não prova que o modelo deixou de ser free.
            allowlist = allowed_by_probe
        else:
            allowlist = allowed_by_probe & allowed_by_badge
            logging.info(
                "NVIDIA: interseção probe (%d) ∩ badge oficial (%d) = %d.",
                len(allowed_by_probe), len(allowed_by_badge), len(allowlist),
            )
    else:
        allowlist = configured_allowlist or {
            normalize(x)
            for x in DEFAULT_NVIDIA_FREE_MODELS
        }

    result = []

    for raw in raw_models:
        mid = model_id(raw)
        normalized = normalize(mid)

        # A API /models não informa preço: o gate é o probe (discovery)
        # ou a allowlist (modo rígido).
        if normalized not in allowlist:
            continue

        item = enrich(
            raw,
            "nvidia",
            provider="nvidia",
        )

        if base_eligible(item):
            result.append(item)

    logging.info(
        "NVIDIA NIM: %d modelos Free elegíveis.",
        len(result),
    )

    return result


# =============================================================================
# UNIÃO DAS FONTES
# =============================================================================

# =============================================================================
# GOOGLE AI STUDIO (Gemini, plano gratuito da chave)
# =============================================================================
# Não há preço no catálogo: "free" = a chave está no free tier e o modelo responde.
# Modelo pago para a chave → probe devolve 429 com "limit: 0" → mark_not_free().

GOOGLE_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
GOOGLE_OPENAI_BASE = GOOGLE_API_BASE + "/openai"
_GOOGLE_SKIP = ("tts", "image", "transcribe", "omni", "nano-banana", "embedding",
                "customtools", "-live", "robotics", "computer-use", "aqa", "learnlm")


def google_key() -> Optional[str]:
    # Valores curtos (placeholder) não são chave: o .env pode ter GEMINI_API_KEY lixo.
    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
        value = (os.environ.get(name) or "").strip()
        if len(value) >= 20:
            return value
    return None


def google_key_env() -> str:
    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
        if len((os.environ.get(name) or "").strip()) >= 20:
            return name
    return "GOOGLE_API_KEY"


def fetch_google() -> List[Dict[str, Any]]:
    key = google_key()
    if not key:
        logging.warning("Google: GOOGLE_API_KEY ausente.")
        return []

    headers = {
        "x-goog-api-key": key,
        "Accept": "application/json",
        "User-Agent": "Hermes-Free-MultiProvider-Selector/4.0",
    }
    raw_models: List[Dict[str, Any]] = []
    page = ""
    try:
        for _ in range(10):
            url = GOOGLE_API_BASE + "/models?pageSize=200" + (
                "&pageToken=" + urllib.parse.quote(page) if page else "")
            payload = http_json(url, headers=headers)
            raw_models.extend(payload.get("models") or [])
            page = payload.get("nextPageToken") or ""
            if not page:
                break
    except Exception as exc:
        logging.warning("Google indisponível: %s", exc)
        return []

    result = []
    for raw in raw_models:
        mid = str(raw.get("name") or "").removeprefix("models/")
        low = mid.lower()
        if (not low.startswith("gemini-") or low.endswith("-latest")
                or any(t in low for t in _GOOGLE_SKIP)
                or "generateContent" not in (raw.get("supportedGenerationMethods") or [])):
            continue
        item = enrich({
            "id": mid,
            "name": raw.get("displayName") or mid,
            "description": raw.get("description") or "",
            "context_length": raw.get("inputTokenLimit") or 0,
        }, "google")
        if base_eligible(item):
            result.append(item)

    logging.info("Google AI Studio: %d modelos Gemini elegíveis (free tier validado no probe).",
                 len(result))
    return result


# =============================================================================
# OPENAI via login ChatGPT (provider openai-codex do Hermes, OAuth)
# =============================================================================
# Sem API key: usa o access_token que o Hermes guarda em $HERMES_HOME/auth.json,
# SÓ LEITURA — nunca renova (gastar o refresh_token rotativo derrubaria o login
# do Hermes). Disponibilidade vem de /wham/usage (GET grátis, não consome cota);
# o plano free do ChatGPT tem cota mensal pequena para o Codex.

CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
_CODEX_STATUS: Dict[str, Any] = {}


CODEX_TOKEN_SKEW_S = 300
# Renovação delegada ao PRÓPRIO Hermes (`hermes auth refresh openai-codex`), que
# grava o par rotativo com trava no auth.json — o seletor nunca usa o refresh_token
# diretamente. Desligue com HERMES_CODEX_REFRESH=0.
CODEX_REFRESH = os.environ.get("HERMES_CODEX_REFRESH", "1").strip().lower() not in ("0", "false", "no")


def _jwt_claims(token: Any) -> Optional[Dict[str, Any]]:
    import base64
    if not isinstance(token, str) or token.count(".") < 2:
        return None
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (ValueError, TypeError):
        return None
    return claims if isinstance(claims, dict) else None


def _read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    try:
        # utf-8-sig: no Windows o auth.json pode ter BOM e o encoding padrão é cp1252.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _codex_candidates() -> Tuple[List[Tuple[str, str, Optional[str]]], List[str]]:
    """[(origem, access_token, pool_entry_id)], + notas de diagnóstico."""
    notes: List[str] = []
    out: List[Tuple[str, str, Optional[str]]] = []
    auth = _read_json_file(HERMES_HOME / "auth.json")
    if auth is None:
        notes.append(f"{HERMES_HOME / 'auth.json'} ausente/ilegível")
    else:
        prov = (auth.get("providers") or {}).get("openai-codex") or {}
        tokens = prov.get("tokens") if isinstance(prov.get("tokens"), dict) else {}
        if tokens.get("access_token"):
            out.append(("auth.json:providers", tokens["access_token"], None))
        pool = (auth.get("credential_pool") or {}).get("openai-codex") or []
        for entry in pool if isinstance(pool, list) else []:
            if isinstance(entry, dict):
                tok = entry.get("access_token") or entry.get("runtime_api_key")
                if tok:
                    out.append((f"auth.json:pool:{entry.get('id') or '?'}", tok, entry.get("id")))
        if not out:
            notes.append("auth.json sem tokens openai-codex")
    codex_home = Path(os.environ.get("CODEX_HOME", "").strip() or Path.home() / ".codex")
    cli = _read_json_file(codex_home / "auth.json")
    cli_tokens = (cli or {}).get("tokens") if isinstance((cli or {}).get("tokens"), dict) else {}
    if cli_tokens.get("access_token"):
        out.append(("codex-cli", cli_tokens["access_token"], None))
    return out, notes


def _codex_pick(cands: List[Tuple[str, str, Optional[str]]], notes: List[str]):
    """Primeiro token JWT válido (> CODEX_TOKEN_SKEW_S para expirar)."""
    for origin, token, _ in cands:
        claims = _jwt_claims(token)
        if claims is None:
            notes.append(f"{origin}: não é JWT")
            continue
        left = claims.get("exp", 0) - time.time()
        if left < CODEX_TOKEN_SKEW_S:
            notes.append(f"{origin}: expirado/expirando ({int(left)}s)")
            continue
        return origin, token, claims
    return None


def _codex_refresh_via_hermes(cands: List[Tuple[str, str, Optional[str]]], notes: List[str]) -> bool:
    """Pede ao Hermes para renovar o login (ele mesmo grava auth.json com trava)."""
    hermes = shutil.which("hermes")
    if not hermes:
        notes.append("CLI `hermes` não encontrado no PATH — sem renovação")
        return False
    pool_ids = [pid for origin, _, pid in cands if pid]
    cmd = [hermes, "auth", "refresh", "openai-codex"] + (pool_ids[:1] if len(pool_ids) > 1 else [])
    env = {**os.environ, "HERMES_HOME": str(HERMES_HOME)}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90, env=env,
                              encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        notes.append(f"hermes auth refresh falhou: {exc}")
        return False
    if proc.returncode != 0:
        notes.append(f"hermes auth refresh rc={proc.returncode}: "
                     f"{((proc.stderr or proc.stdout or '').strip().splitlines() or [''])[-1][:160]}")
        return False
    logging.info("OpenAI (login ChatGPT): token renovado pelo Hermes (hermes auth refresh).")
    return True


def _codex_token() -> Optional[Tuple[str, Dict[str, str]]]:
    """(access_token, headers) do login openai-codex, ou None com motivo no log.

    Ordem: auth.json (providers -> credential_pool) -> Codex CLI. Se só houver token
    expirado, pede ao Hermes para renovar (HERMES_CODEX_REFRESH=1, padrão) e relê."""
    cands, notes = _codex_candidates()
    picked = _codex_pick(cands, notes)
    if picked is None and cands and CODEX_REFRESH and READ_ONLY:
        # R9: `hermes auth refresh` reescreve auth.json — proibido em dry-run.
        notes.append("refresh do token pulado (dry-run read-only)")
    elif picked is None and cands and CODEX_REFRESH and _codex_refresh_via_hermes(cands, notes):
        cands, more = _codex_candidates()
        notes += more
        picked = _codex_pick(cands, notes)
    if picked is None:
        _CODEX_STATUS["reason"] = "; ".join(notes) or "nenhuma credencial openai-codex"
        return None
    origin, token, claims = picked
    info = claims.get("https://api.openai.com/auth") or {}
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "codex-cli",
        "originator": "codex_cli_rs",
    }
    if info.get("chatgpt_account_id"):
        headers["ChatGPT-Account-ID"] = info["chatgpt_account_id"]
    _CODEX_STATUS["plan"] = info.get("chatgpt_plan_type") or "?"
    _CODEX_STATUS["origin"] = origin
    return token, headers


def codex_usage_ok(headers: Dict[str, str]) -> bool:
    """Consulta a cota sem gastar requisição. Grava o estado em _CODEX_STATUS."""
    try:
        usage = http_json(CODEX_USAGE_URL, headers=headers, max_retries=1)
    except Exception as exc:
        _CODEX_STATUS["error"] = str(exc)[:200]
        return False
    rl = usage.get("rate_limit") or {}
    windows = [w for w in (rl.get("primary_window"), rl.get("secondary_window")) if w]
    _CODEX_STATUS["used_percent"] = max((w.get("used_percent") or 0 for w in windows), default=0)
    resets = [w.get("reset_at") for w in windows if (w.get("used_percent") or 0) >= 100]
    if resets:
        _CODEX_STATUS["reset_at"] = max(resets)
    return bool(rl.get("allowed", True)) and not rl.get("limit_reached")


def fetch_openai_codex() -> List[Dict[str, Any]]:
    cred = _codex_token()
    if not cred:
        logging.warning("OpenAI (login ChatGPT): sem token válido — fonte ignorada. Motivo: %s. "
                        "Corrija com: hermes auth refresh openai-codex (ou hermes auth add "
                        "openai-codex).", _CODEX_STATUS.get("reason"))
        return []
    _, headers = cred
    if not codex_usage_ok(headers):
        reset = _CODEX_STATUS.get("reset_at")
        when = dt.datetime.fromtimestamp(reset).strftime("%d/%m %H:%M") if reset else "?"
        logging.warning("OpenAI (login ChatGPT, plano %s): cota do Codex esgotada "
                        "(%s%%) até %s — fonte ignorada nesta execução.",
                        _CODEX_STATUS.get("plan"), _CODEX_STATUS.get("used_percent"), when)
        return []
    try:
        payload = http_json(CODEX_BASE_URL + "/models?client_version=99.0.0", headers=headers)
    except Exception as exc:
        logging.warning("OpenAI (login ChatGPT, origem %s): catálogo indisponível: %s",
                        _CODEX_STATUS.get("origin"), exc)
        return []

    result = []
    for raw in payload.get("models") or []:
        slug = raw.get("slug") or ""
        if not slug or raw.get("visibility") != "list":
            continue
        item = enrich({
            "id": slug,
            "name": raw.get("display_name") or slug,
            "description": raw.get("description") or "",
            "context_length": raw.get("context_window") or 0,
        }, "openai-codex")
        if base_eligible(item):
            result.append(item)
    logging.info("OpenAI (login ChatGPT, plano %s, cota usada %s%%): %d modelos elegíveis.",
                 _CODEX_STATUS.get("plan"), _CODEX_STATUS.get("used_percent"), len(result))
    return result


def collect_models() -> List[Dict[str, Any]]:
    models: List[Dict[str, Any]] = []

    collectors = (
        fetch_openrouter,
        fetch_nous,
        fetch_cloudflare,
        fetch_nvidia,
        fetch_google,
        fetch_openai_codex,
    )

    for collector in collectors:
        try:
            models.extend(collector())
        except Exception:
            logging.exception(
                "Erro inesperado no collector %s",
                collector.__name__,
            )

    # Remover duplicata exata de source+id.
    unique: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for model in models:
        key = (
            str(model["_source"]),
            str(model["_model_id"]),
        )

        current = unique.get(key)

        if current is None:
            unique[key] = model
            continue

        # Mantém a versão com maior score geral.
        if score_role(model, "main") > score_role(current, "main"):
            unique[key] = model

    models = list(unique.values())

    logging.info(
        "Total consolidado: %d rotas/modelos elegíveis.",
        len(models),
    )

    return models


# =============================================================================
# CONFIABILIDADE (persistente) — latência + falhas entre execuções
# =============================================================================

def load_reliability() -> Dict[str, Any]:
    try:
        return json.loads(RELIABILITY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_reliability(rel: Dict[str, Any]) -> None:
    if _writes_blocked("reliability.json"):
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        _atomic_write_text(
            RELIABILITY_FILE,
            json.dumps(rel, ensure_ascii=False, indent=2),
        )
    except OSError:
        pass


def _rel_key(model: Dict[str, Any]) -> str:
    """Chave por fonte+família: a mesma família em providers distintos tem
    confiabilidade distinta (um Qwen via Nous pode ser rápido e via NVIDIA lento)."""
    return f"{model['_source']}::{model['_family']}"


def record_reliability(rel: Dict[str, Any], model: Dict[str, Any],
                       *, ok: bool, latency_ms: Optional[float]) -> None:
    """Atualiza EMA de latência + contador de falhas consecutivas do modelo."""
    k = _rel_key(model)
    e = rel.setdefault(k, {"fails": 0, "ema_ms": None, "last_ok": None, "samples": 0})
    e["samples"] = int(e.get("samples", 0)) + 1
    if ok:
        e["fails"] = 0
        if latency_ms is not None:
            prev = e.get("ema_ms")
            e["ema_ms"] = (
                float(latency_ms) if prev is None
                else REL_EMA_ALPHA * float(latency_ms) + (1 - REL_EMA_ALPHA) * float(prev)
            )
        e["last_ok"] = dt.datetime.now(dt.timezone.utc).isoformat()
    else:
        e["fails"] = int(e.get("fails", 0)) + 1


def is_quarantined(rel: Dict[str, Any], model: Dict[str, Any]) -> bool:
    """True se o modelo acumulou falhas consecutivas demais (não vale re-sondar)."""
    e = rel.get(_rel_key(model))
    return bool(e) and int(e.get("fails", 0)) >= REL_DEAD_FAILS


def reliability_penalty(rel: Dict[str, Any], model: Dict[str, Any]) -> float:
    """Pontos a DESCONTAR do score por baixa confiabilidade: latência alta
    (EMA entre SOFT e HARD → 0..MAX) + falhas recentes (×fails, teto 2)."""
    e = rel.get(_rel_key(model))
    if not e:
        return 0.0

    penalty = 0.0

    ema = e.get("ema_ms")
    if ema is not None and ema > REL_LAT_SOFT_MS:
        frac = (float(ema) - REL_LAT_SOFT_MS) / max(1.0, REL_LAT_HARD_MS - REL_LAT_SOFT_MS)
        penalty += max(0.0, min(1.0, frac)) * REL_LAT_MAX_PENALTY

    fails = int(e.get("fails", 0))
    if fails > 0:
        penalty += REL_FAIL_PENALTY * min(fails, 2)

    return penalty


# =============================================================================
# CATÁLOGO (P1) — auditoria do que foi encontrado/validado como Free
# =============================================================================

def _free_reason(model: Dict[str, Any]) -> str:
    """Por que este modelo é considerado Free, para auditoria."""
    source = model["_source"]
    mid = model["_model_id"].lower()

    if source == "openrouter":
        if ":free" in mid:
            return "openrouter:suffix-free"
        return "openrouter:pricing-zero"
    if source == "nous":
        if ":free" in mid:
            return "nous:suffix-free"
        return "nous:pricing-zero"
    if source == "nvidia":
        return "nvidia:allowlist-free-endpoint"
    if source == "cloudflare":
        return "cloudflare:workers-ai-free-tier"
    if source == "google":
        return "google:ai-studio-free-tier"
    if source == "openai-codex":
        return f"openai-codex:chatgpt-{_CODEX_STATUS.get('plan', '?')}-plan"
    return "unknown"


def build_catalog(models: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    catalog: List[Dict[str, Any]] = []

    for model in sorted(
        models,
        key=lambda m: (m["_source"], -int(m.get("_context") or 0), m["_model_id"]),
    ):
        caps = model["_caps"]
        catalog.append({
            "source": model["_source"],
            "provider": provider_for_config(model),
            "model": model["_model_id"],
            "family": model["_family"],
            "context": int(model.get("_context") or 0),
            "free_reason": _free_reason(model),
            "aa": model.get("_aa"),
            "capabilities": {
                "coding": round(caps["coding"]),
                "reasoning": round(caps["reasoning"]),
                "agentic": round(caps["agentic"]),
                "tools": round(caps["tools"]),
                "long_context": round(caps["long_context"]),
                "general": round(caps["general"]),
            },
        })

    return catalog


def write_catalog(models: List[Dict[str, Any]]) -> None:
    """Grava catalog.json + catalog.yaml ANTES da seleção (fonte de auditoria)."""
    if _writes_blocked("catalog.json/catalog.yaml"):
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    catalog = build_catalog(models)

    payload = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "total": len(catalog),
        "by_source": {
            src: sum(1 for c in catalog if c["source"] == src)
            for src in SOURCE_ORDER
        },
        "min_context": MIN_CONTEXT,
        "models": catalog,
    }

    CATALOG_JSON.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    CATALOG_YAML.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    logging.info(
        "Catálogo gravado: %s (%d modelos) e %s",
        CATALOG_JSON, len(catalog), CATALOG_YAML,
    )


# =============================================================================
# FAMÍLIA / ROUTES
# =============================================================================

def group_by_family(
    models: List[Dict[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:

    groups: Dict[str, List[Dict[str, Any]]] = {}

    for model in models:
        groups.setdefault(
            model["_family"],
            [],
        ).append(model)

    return groups


def best_route_for_family(
    models: List[Dict[str, Any]],
    role: str,
    used_sources: Optional[Set[str]] = None,
) -> Optional[Dict[str, Any]]:

    used_sources = used_sources or set()

    def route_score(model: Dict[str, Any]) -> float:
        score = score_role(model, role)

        source = model["_source"]

        # Pequeno bônus para diversidade.
        if source not in used_sources:
            score += SOURCE_BONUS.get(source, 0)

        # Preferência por contexto adequado.
        if model["_context"] >= MIN_CONTEXT:
            score += 3

        return score

    if not models:
        return None

    return max(models, key=route_score)


def family_candidates(
    models: List[Dict[str, Any]],
    role: str,
    used_families: Set[str],
    used_sources: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:

    groups = group_by_family(models)

    result = []

    for family, routes in groups.items():
        if family in used_families:
            continue

        best = best_route_for_family(
            routes,
            role,
            used_sources=used_sources,
        )

        if best:
            candidate = copy.deepcopy(best)
            candidate["_role_score"] = score_role(candidate, role)
            result.append(candidate)

    return result


# =============================================================================
# MAIN
# =============================================================================

def choose_main(
    models: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:

    candidates = family_candidates(
        models,
        "main",
        used_families=set(),
        used_sources=set(),
    )

    if not candidates:
        return None

    return max(
        candidates,
        key=lambda m: (
            m["_role_score"]
            + SOURCE_BONUS.get(m["_source"], 0)
        ),
    )


# =============================================================================
# MOA
# =============================================================================

def _unused_source_candidates(
    models: List[Dict[str, Any]],
    role: str,
    used_families: Set[str],
    used_sources: Set[str],
) -> List[Dict[str, Any]]:
    """Candidatos só de providers ainda não usados (1 agente por provider:
    evita estourar o rate limit de um provider com várias chamadas paralelas
    do MoA/council). Sem candidato em provider novo → aceita repetir."""
    fresh = [m for m in models if m["_source"] not in used_sources]
    return (
        family_candidates(fresh, role, used_families, used_sources)
        or family_candidates(models, role, used_families, used_sources)
    )


def choose_moa(
    models: List[Dict[str, Any]],
    used_families: Set[str],
    used_sources: Set[str],
) -> Optional[Dict[str, Any]]:

    candidates = _unused_source_candidates(
        models,
        "moa",
        used_families,
        used_sources,
    )

    if not candidates:
        return None

    return max(
        candidates,
        key=lambda m: (
            m["_role_score"]
            + (4 if m["_source"] not in used_sources else 0)
        ),
    )


# =============================================================================
# MOA REFERENCE MODELS
# =============================================================================

# Quantos reference models o MoA consulta antes do aggregator (0 = não mexe).
MOA_REFERENCE_COUNT = int(os.environ.get("HERMES_MOA_REFERENCE_COUNT", "2"))


def _vendor(model: Dict[str, Any]) -> str:
    """Fabricante do modelo (prefixo do ID, sem @cf/). laguna-s e laguna-xs
    são famílias distintas mas o mesmo vendor (poolside)."""
    mid = str(model.get("_model_id") or "").lower()
    if mid.startswith("@cf/"):
        mid = mid[4:]
    return mid.split("/", 1)[0] if "/" in mid else mid


def choose_moa_references(
    models: List[Dict[str, Any]],
    used_families: Set[str],
    used_sources: Set[str],
    count: int = MOA_REFERENCE_COUNT,
    used_vendors: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """Top-N para moa.reference_models: famílias distintas entre si e do
    MAIN/aggregator (perspectivas diferentes = o ponto do MoA); papel "moa"
    (intel-pesado). Prefere fabricante inédito (+8) e provider inédito (+3);
    repete fabricante só se não houver alternativa."""
    selected: List[Dict[str, Any]] = []
    families = set(used_families)
    sources = set(used_sources)
    vendors = set(used_vendors or set())

    for _ in range(max(0, count)):
        candidates = _unused_source_candidates(models, "moa", families, sources)
        if not candidates:
            break
        chosen = max(
            candidates,
            key=lambda m: (
                m["_role_score"]
                + (8 if _vendor(m) not in vendors else 0)
                + (3 if m["_source"] not in sources else 0)
            ),
        )
        selected.append(chosen)
        families.add(chosen["_family"])
        sources.add(chosen["_source"])
        vendors.add(_vendor(chosen))

    return selected


# =============================================================================
# FALLBACKS
# =============================================================================

FALLBACK_PROFILES = [
    (
        "coding-agent",
        "Coding / Agent / Tool use",
        "coding",
    ),
    (
        "reasoning",
        "Reasoning / Analysis",
        "reasoning",
    ),
    (
        "long-context",
        "Long Context / General",
        "long_context",
    ),
]


def capability_distance(
    a: Dict[str, float],
    b: Dict[str, float],
) -> float:

    keys = (
        "coding",
        "reasoning",
        "agentic",
        "tools",
        "long_context",
        "general",
    )

    return sum(
        abs(a[k] - b[k])
        for k in keys
    ) / len(keys)


def fallback_score(
    model: Dict[str, Any],
    profile: str,
    selected: List[Dict[str, Any]],
    used_sources: Set[str],
) -> float:

    base = score_role(model, profile)

    if model["_source"] not in used_sources:
        base += 5

    if not selected:
        return base

    caps = model["_caps"]

    # Penaliza redundância com o conjunto já escolhido.
    redundancy = 0.0

    for previous in selected:
        redundancy += 100 - capability_distance(
            caps,
            previous["_caps"],
        )

    redundancy /= len(selected)

    # A ideia é preferir capacidades diferentes.
    base -= redundancy * 0.10

    # Diversidade de PROVEDOR na cadeia de fallback: cotas são por conta/chave
    # (ex.: Cloudflare neurons, Google req/dia), então dois fallbacks do mesmo
    # provider caem JUNTOS quando a cota do dia esgota — foi o que derrubou o
    # turno de 10/10 16:28 (chain [CF, gemini-3.6, gemini-3.5]: CF 4006 +
    # 2 gemini em cooldown = cadeia morta). Penalidade pesada na repetição;
    # ainda permite quando não há candidato em outra fonte.
    if any(p["_source"] == model["_source"] for p in selected):
        base -= 25

    return base


def choose_fallbacks(
    models: List[Dict[str, Any]],
    used_families: Set[str],
    used_sources: Set[str],
) -> List[Dict[str, Any]]:

    selected: List[Dict[str, Any]] = []
    families = set(used_families)
    sources = set(used_sources)

    for profile_name, label, role in FALLBACK_PROFILES:
        candidates = family_candidates(
            models,
            role,
            families,
            sources,
        )

        if not candidates:
            logging.warning(
                "Não foi encontrado fallback para perfil %s.",
                profile_name,
            )
            continue

        ranked = sorted(
            candidates,
            key=lambda model: fallback_score(
                model,
                role,
                selected,
                sources,
            ),
            reverse=True,
        )

        chosen = ranked[0]

        chosen["_fallback_profile"] = profile_name
        chosen["_fallback_label"] = label
        chosen["_fallback_score"] = fallback_score(
            chosen,
            role,
            selected,
            sources,
        )

        selected.append(chosen)
        families.add(chosen["_family"])
        sources.add(chosen["_source"])

        if len(selected) >= FALLBACK_COUNT:
            break

    return selected


# =============================================================================
# CURRENT CONFIG / SWITCH POLICY
# =============================================================================

def load_config() -> Dict[str, Any]:
    if not CONFIG_FILE.exists():
        raise RuntimeError(
            f"Config do Hermes não encontrada: {CONFIG_FILE}"
        )

    data = yaml.safe_load(
        CONFIG_FILE.read_text(encoding="utf-8")
    )

    if data is None:
        data = {}

    if not isinstance(data, dict):
        raise RuntimeError(
            "config.yaml não contém um objeto YAML válido."
        )

    return data


def current_main(config: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    model = config.get("model")

    if not isinstance(model, dict):
        return None, None

    return (
        str(model.get("default") or "") or None,
        str(model.get("provider") or "") or None,
    )


def current_review(config: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    auxiliary = config.get("auxiliary")

    if not isinstance(auxiliary, dict):
        return None, None

    review = auxiliary.get("review")

    if not isinstance(review, dict):
        return None, None

    return (
        str(review.get("model") or "") or None,
        str(review.get("provider") or "") or None,
    )


def current_fallbacks(
    config: Dict[str, Any],
) -> List[Tuple[str, str]]:

    raw = config.get("fallback_providers")

    if not isinstance(raw, list):
        return []

    result = []

    for item in raw:
        if not isinstance(item, dict):
            continue

        provider = str(item.get("provider") or "")
        model = str(item.get("model") or "")

        if provider and model:
            result.append((provider, model))

    return result


def find_current(
    models: List[Dict[str, Any]],
    model_id_value: Optional[str],
    provider: Optional[str],
) -> Optional[Dict[str, Any]]:

    if not model_id_value:
        return None

    # Primeiro tenta provider + ID.
    for model in models:
        if (
            model["_model_id"] == model_id_value
            and (
                not provider
                or model["_provider"] == provider
                or model["_source"] == provider
            )
        ):
            return model

    # Depois só ID.
    for model in models:
        if model["_model_id"] == model_id_value:
            return model

    return None


def should_switch(
    current: Optional[Dict[str, Any]],
    candidate: Dict[str, Any],
    role: str,
    force: bool,
) -> bool:

    if force or current is None:
        return True

    # Mesma família/mesma rota: não mexe.
    if (
        current["_family"] == candidate["_family"]
        and current["_model_id"] == candidate["_model_id"]
    ):
        return False

    current_score = score_role(current, role)
    candidate_score = score_role(candidate, role)

    return candidate_score >= current_score + MIN_IMPROVEMENT


# =============================================================================
# CONFIG WRITING
# =============================================================================

# Endpoints reais usados no config.yaml do Hermes.
# nous e cloudflare roteiam como provider "custom" + key_env (o provider nativo
# "nous" exige OAuth device-code; "custom" + Bearer key_env contorna).
# O account id vem do .env (carregado em run(), DEPOIS do import) — por isso a
# base_url da Cloudflare é resolvida na hora de usar, nunca como constante.
CLOUDFLARE_BASE_URL_TMPL = "https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1"

PROVIDER_ENDPOINTS = {
    "openrouter": {
        "provider": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "key_env": None,
    },
    "nvidia": {
        "provider": "nvidia",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "key_env": None,
    },
    "nous": {
        "provider": "custom",
        "base_url": NOUS_BASE_URL,
        "key_env": "NOUS_API_KEY",
    },
    "cloudflare": {
        "provider": "custom",
        "base_url": CLOUDFLARE_BASE_URL_TMPL,
        "key_env": "CLOUDFLARE_API_TOKEN",
    },
    # Provider nativo do Hermes (GeminiNativeClient). key_env fixa a chave válida:
    # sem ela o pool do Hermes pode rotacionar para um GEMINI_API_KEY placeholder.
    "google": {
        "provider": "gemini",
        "base_url": GOOGLE_API_BASE,
        "key_env": "GOOGLE_API_KEY",
    },
    # OAuth gerenciado pelo Hermes (auth.json): sem key_env.
    "openai-codex": {
        "provider": "openai-codex",
        "base_url": CODEX_BASE_URL,
        "key_env": None,
    },
}


def provider_for_config(model: Dict[str, Any]) -> str:
    source = model["_source"]

    endpoint = PROVIDER_ENDPOINTS.get(source)
    if endpoint is None:
        raise RuntimeError(
            f"Provider sem configuração conhecida: {source}"
        )

    return endpoint["provider"]


def config_entry(model: Dict[str, Any]) -> Dict[str, Any]:
    """Monta a entrada provider/model/base_url/[key_env] no formato exato que o
    Hermes carrega hoje (igual às entradas já funcionando em fallback_providers)."""
    source = model["_source"]

    endpoint = PROVIDER_ENDPOINTS.get(source)
    if endpoint is None:
        raise RuntimeError(
            f"Provider sem configuração conhecida: {source}"
        )

    entry: Dict[str, Any] = {
        "provider": endpoint["provider"],
        "model": model["_model_id"],
        "base_url": endpoint["base_url"].format(
            account=os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
        ),
    }

    if endpoint["key_env"]:
        entry["key_env"] = (google_key_env() if source == "google"
                            else endpoint["key_env"])

    return entry


def apply_config(
    original: Dict[str, Any],
    main: Dict[str, Any],
    moa: Optional[Dict[str, Any]],
    fallbacks: List[Dict[str, Any]],
    moa_refs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Grava a seleção nos caminhos REAIS do config.yaml do Hermes:

      - model.default / model.provider / model.base_url
      - moa.aggregator + moa.presets.default.aggregator  (MOA/REVIEW)
      - moa.reference_models + moa.presets.default.reference_models
        (só se moa_refs não-vazio; senão preserva o que existe)
      - auxiliary.moa_aggregator + auxiliary.moa_reference
      - fallback_providers  (cadeia completa, SEM repetir o MAIN)

    O MAIN é excluído de fallback_providers: fallback é rede de segurança por-turno;
    não faz sentido o MAIN aparecer de novo logo abaixo de si mesmo.
    """
    config = copy.deepcopy(original)

    main_entry = config_entry(main)
    main_family = main["_family"]

    # ---- model.default (MAIN) ----
    model_cfg = config.setdefault("model", {})
    if not isinstance(model_cfg, dict):
        model_cfg = {}
        config["model"] = model_cfg

    model_cfg["default"] = main_entry["model"]
    model_cfg["provider"] = main_entry["provider"]
    model_cfg["base_url"] = main_entry["base_url"]

    # ---- MOA / REVIEW ----
    # Agregador MoA no formato do config real (provider/model/base_url[/key_env]).
    if moa:
        agg = config_entry(moa)
    else:
        agg = main_entry  # fallback defensivo: MoA cai no MAIN se não houver MOA

    moa_cfg = config.setdefault("moa", {})
    if not isinstance(moa_cfg, dict):
        moa_cfg = {}
        config["moa"] = moa_cfg

    moa_cfg["aggregator"] = copy.deepcopy(agg)

    # Reference models: formato {provider, model, base_url, [key_env], enabled}.
    ref_cfg: Optional[List[Dict[str, Any]]] = None
    if moa_refs:
        ref_cfg = []
        for ref in moa_refs:
            e = config_entry(ref)
            e["enabled"] = True
            ref_cfg.append(e)
        moa_cfg["reference_models"] = copy.deepcopy(ref_cfg)

    presets = moa_cfg.setdefault("presets", {})
    if isinstance(presets, dict):
        default_preset = presets.setdefault("default", {})
        if isinstance(default_preset, dict):
            default_preset["aggregator"] = copy.deepcopy(agg)
            if ref_cfg is not None:
                default_preset["reference_models"] = copy.deepcopy(ref_cfg)

    # ---- auxiliary.moa_aggregator / auxiliary.moa_reference ----
    auxiliary = config.setdefault("auxiliary", {})
    if not isinstance(auxiliary, dict):
        auxiliary = {}
        config["auxiliary"] = auxiliary

    for aux_key in ("moa_aggregator", "moa_reference"):
        aux_entry = auxiliary.setdefault(aux_key, {})
        if not isinstance(aux_entry, dict):
            aux_entry = {}
            auxiliary[aux_key] = aux_entry

        aux_entry["provider"] = agg["provider"]
        aux_entry["model"] = agg["model"]
        aux_entry["base_url"] = agg["base_url"]
        if agg.get("key_env"):
            # mantém api_key vazio; a credencial vem do key_env no provider
            aux_entry["api_key"] = ""

    # ---- fallback_providers (completos, sem repetir o MAIN) ----
    fallback_cfg: List[Dict[str, Any]] = []
    seen_families = {main_family}

    for item in fallbacks:
        if item["_family"] in seen_families:
            continue
        fallback_cfg.append(config_entry(item))
        seen_families.add(item["_family"])

    config["fallback_providers"] = fallback_cfg

    return config


def _new_file_mode() -> Optional[int]:
    """Permission bits a NEW file must get: what ``open(path, "w")`` would produce.

    ``tempfile.mkstemp`` always creates at 0600, so publishing a fresh state file through a
    temp file would silently tighten it to owner-only — these state files are shared state
    (0664 under umask 002 here), not secrets. POSIX only: Windows mode bits are synthetic
    and there ``os.chmod`` only toggles the read-only flag.
    """
    if os.name != "posix":
        return None
    try:
        mask = os.umask(0o077)
    except OSError:
        return 0o644
    try:
        os.umask(mask)
    except OSError:
        pass
    return 0o666 & ~mask


def _existing_file_mode(path: Path) -> Optional[int]:
    """Permission bits of *path* when it exists, else ``None``."""
    try:
        return stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    except OSError:
        return None


def _publish_target(path: Path) -> Path:
    """The real file a write must land on.

    A symlinked destination is resolved, so the atomic rename replaces the REAL file and the
    symlink survives: the destination keeps the semantics of the previous ``Path.write_text()``
    (which followed the link) without the partial-write window. The temp file is staged in the
    resolved file's own directory, so the rename stays inside one filesystem (no EXDEV).
    """
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def _replace_atomic(tmp_name: str, target: Path) -> None:
    """``os.replace`` with a bounded retry for Windows contention.

    On Windows a rename onto a file another process still holds open fails with winerror
    5/32/33 (PermissionError); POSIX ``os.replace`` has no such case. After the retries the
    OSError propagates — it is never swallowed.
    """
    attempts = 5 if os.name == "nt" else 1
    for attempt in range(attempts):
        try:
            os.replace(tmp_name, str(target))
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(0.05 * (attempt + 1))


def _atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Write *content* to *path* atomically (temp file + fsync + rename).

    The destination is never left partially written: the payload lands in a temp file in the
    destination's own directory, is flushed and fsync'd, and only then replaces the target
    with a single rename. The temp file is removed on any failure (including KeyboardInterrupt)
    and the original error is never masked by that cleanup.

    Permissions: an existing file keeps its own bits; a new file gets what
    ``open(path, "w")`` would have given it (0o666 & ~umask) — never an indiscriminate 0600.
    Symlinks are resolved first (see :func:`_publish_target`), so the link survives and the
    real file is replaced — the same destination the previous ``Path.write_text()`` reached.
    """
    dest = Path(path)
    real = _publish_target(dest)
    mode = _existing_file_mode(real)
    if mode is None:
        mode = _new_file_mode()

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{real.name}.",
        suffix=".tmp",
        dir=str(real.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            if mode is not None and hasattr(os, "fchmod"):
                # Apply the final bits BEFORE the rename, so the published file never
                # transits through mkstemp's 0600. Windows has no fchmod — the os.chmod
                # after the replace is the only path there.
                os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_atomic(tmp_name, real)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)

    if mode is not None:
        with contextlib.suppress(OSError):
            os.chmod(real, mode)


def atomic_write_yaml(
    path: Path,
    data: Dict[str, Any],
) -> None:

    if READ_ONLY:  # R9: nunca deve ser alcançado em dry-run
        raise SelectionAborted("atomic_write_yaml chamado em modo read-only")

    content = yaml.safe_dump(
        data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )

    fd, tmp_name = tempfile.mkstemp(
        prefix=".config.yaml.",
        dir=str(path.parent),
        text=True,
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

        os.replace(tmp_name, path)

    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def backup_config() -> Path:
    if READ_ONLY:  # R9: nunca deve ser alcançado em dry-run
        raise SelectionAborted("backup_config chamado em modo read-only")
    timestamp = dt.datetime.now().strftime(
        "%Y%m%d-%H%M%S"
    )

    backup = CONFIG_FILE.with_name(
        f"{CONFIG_FILE.name}.bak.{timestamp}"
    )

    shutil.copy2(CONFIG_FILE, backup)

    return backup


# =============================================================================
# OUTPUT
# =============================================================================

def print_model(
    label: str,
    model: Optional[Dict[str, Any]],
) -> None:

    if not model:
        print(f"{label}: —")
        return

    caps = model["_caps"]

    print(f"{label}:")
    print(f"  source:    {model['_source']}")
    print(f"  provider:  {provider_for_config(model)}")
    print(f"  model:     {model['_model_id']}")
    print(f"  family:    {model['_family']}")
    print(f"  context:   {model['_context']:,}")

    print(
        "  caps:      "
        f"coding={caps['coding']:.0f} "
        f"reasoning={caps['reasoning']:.0f} "
        f"agent={caps['agentic']:.0f} "
        f"tools={caps['tools']:.0f} "
        f"long={caps['long_context']:.0f} "
        f"general={caps['general']:.0f}"
    )

    if "_fallback_label" in model:
        print(
            f"  função:    {model['_fallback_label']}"
        )


def validate_final_selection(
    main: Dict[str, Any],
    moa: Optional[Dict[str, Any]],
    fallbacks: List[Dict[str, Any]],
    moa_refs: Optional[List[Dict[str, Any]]] = None,
) -> None:

    selected = [main]

    if moa:
        selected.append(moa)

    selected.extend(fallbacks)
    selected.extend(moa_refs or [])  # V5.2.2 (R3): REF também é papel exclusivo

    families = [
        item["_family"]
        for item in selected
    ]

    if len(families) != len(set(families)):
        raise SelectionAborted(
            "VALIDAÇÃO FALHOU: mesma família de LLM aparece "
            "em mais de uma posição."
        )

    if len(selected) > 1:
        # Não é obrigatório ter providers diferentes em todas as posições,
        # mas, se houver alternativas, a seleção tenta distribuí-los.
        sources = [
            item["_source"]
            for item in selected
        ]

        logging.info(
            "Diversidade de fontes: %s",
            ", ".join(sources),
        )


# -----------------------------------------------------------------------------
# V5.2.2 — R3: exclusividade de papéis verificada no config RESULTANTE
# -----------------------------------------------------------------------------

def _entry_family(entry: Dict[str, Any], models: List[Dict[str, Any]]) -> str:
    """Família canônica de uma entrada provider/model do config.yaml (mesma regra
    family_key/canonical_family da V5.2; fora do pool, canonical_family do ID)."""
    found = find_current(models, entry.get("model"), entry.get("provider"))
    return found["_family"] if found else canonical_family(entry.get("model"))


def config_roles(config: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """(papel, entrada) de todos os papéis que o seletor grava no config.yaml."""
    roles: List[Tuple[str, Dict[str, Any]]] = []
    m = config.get("model") or {}
    if isinstance(m, dict) and m.get("default"):
        roles.append(("MAIN", {"model": m.get("default"), "provider": m.get("provider")}))
    moa = config.get("moa") or {}
    if isinstance(moa, dict):
        agg = moa.get("aggregator")
        if isinstance(agg, dict) and agg.get("model"):
            roles.append(("MOA", agg))
        for i, r in enumerate(moa.get("reference_models") or [], 1):
            if isinstance(r, dict) and r.get("model"):
                roles.append((f"REF{i}", r))
    for i, f in enumerate(config.get("fallback_providers") or [], 1):
        if isinstance(f, dict) and f.get("model"):
            roles.append((f"FB{i}", f))
    return roles


def filter_preserved_refs(config: Dict[str, Any], models: List[Dict[str, Any]],
                          rejected: Optional[Set[str]] = None) -> int:
    """Sem refs novas, apply_config preserva as refs antigas: remove as que repetem
    família de outro papel (ou entre si). V5.2.3: remove também as de família REPROVADA
    nesta rodada (inclusive alias em outro provedor — o filtro é por família canônica) e as
    que não estão no pool elegível atual (não-free, quarentena, não descobertas).
    Devolve quantas restaram."""
    rejected = rejected or set()
    moa = config.get("moa") or {}
    if not isinstance(moa, dict):
        return 0
    taken = {_entry_family(e, models) for role, e in config_roles(config)
             if not role.startswith("REF")}
    holders = [moa]
    preset = (moa.get("presets") or {}).get("default") if isinstance(moa.get("presets"), dict) else None
    if isinstance(preset, dict):
        holders.append(preset)
    kept_n = 0
    for holder in holders:
        refs = holder.get("reference_models")
        if not isinstance(refs, list):
            continue
        kept, seen = [], set(taken)
        for r in refs:
            fam = _entry_family(r, models) if isinstance(r, dict) else None
            eligible = isinstance(r, dict) and find_current(models, r.get("model"), r.get("provider")) is not None
            why = ("família reprovada nesta rodada" if fam in rejected
                   else "fora do pool elegível atual" if fam and not eligible
                   else "repete outro papel" if not fam or fam in seen else None)
            if why is None and fam:
                kept.append(r)
                seen.add(fam)
            else:
                logging.warning("MoA: reference preservada %s removida (%s).",
                                (r or {}).get("model") if isinstance(r, dict) else r, why)
        holder["reference_models"] = kept
        kept_n = len(kept) if holder is moa else kept_n
    return kept_n


def preserve_legacy_fallbacks(config: Dict[str, Any], models: List[Dict[str, Any]],
                              taken: Set[str], rejected: Set[str], need: int) -> List[Dict[str, Any]]:
    """V5.2.3 (R1): completa os fallbacks aprovados com fallbacks JÁ configurados que não
    foram testados nesta rodada, desde que: estejam no pool elegível atual (regras existentes:
    free, fora de quarentena), não sejam de família reprovada nesta rodada e não repitam a
    família de outro papel. Cada um é marcado `_legacy_untested` e listado no relatório."""
    kept: List[Dict[str, Any]] = []
    for e in config.get("fallback_providers") or []:
        if len(kept) >= need:
            break
        if not isinstance(e, dict) or not e.get("model"):
            continue
        m = find_current(models, e.get("model"), e.get("provider"))
        if m is None:
            logging.warning("FALLBACK legado %s descartado: fora do pool elegível atual.", e.get("model"))
            continue
        if m["_family"] in rejected:
            logging.warning("FALLBACK legado %s descartado: família reprovada nesta rodada.", e.get("model"))
            continue
        if m["_family"] in taken:
            logging.warning("FALLBACK legado %s descartado: repete outro papel.", e.get("model"))
            continue
        legacy = dict(m, _legacy_untested=True)
        kept.append(legacy)
        taken.add(m["_family"])
        _LEGACY_FALLBACKS.add(config_entry(m)["model"])
        logging.warning("FALLBACK legado %s PRESERVADO sem probe nesta rodada (não reprovado).",
                        m["_model_id"])
    return kept


def assert_role_exclusivity(config: Dict[str, Any], models: List[Dict[str, Any]]) -> None:
    """Invariante final antes de gravar: nenhum papel repete a família de outro."""
    seen: Dict[str, str] = {}
    for role, entry in config_roles(config):
        fam = _entry_family(entry, models)
        if fam in seen:
            raise SelectionAborted(
                f"VALIDAÇÃO FALHOU: {role} ({entry.get('model')}) repete a família "
                f"'{fam}' de {seen[fam]}."
            )
        seen[fam] = role


def _role_summary(config: Dict[str, Any]) -> Dict[str, str]:
    return {role: f"{e.get('model')} ({e.get('provider')})"
            + (" [LEGADO NÃO TESTADO]" if role.startswith("FB") and e.get("model") in _LEGACY_FALLBACKS else "")
            for role, e in config_roles(config)}


def print_dry_run_report(current: Dict[str, Any], proposed: Optional[Dict[str, Any]],
                         aborted: Optional[str] = None) -> None:
    """R9: relatório do dry-run — só stdout, nada é gravado."""
    print("\n" + "=" * 84)
    print("DRY-RUN (read-only) — RESULTADO SIMULADO — nenhum arquivo foi gravado")
    print("=" * 84)
    if _PROBE_REJECTIONS:
        print("Rejeitados no probe:")
        for r in _PROBE_REJECTIONS:
            print(f"  ✗ {r['model']} ({r['source']}): {r['reason']}")
    else:
        print("Rejeitados no probe: nenhum")
    if _LEGACY_FALLBACKS:
        print("Fallbacks LEGADOS preservados sem probe nesta rodada (não reprovados): "
              + ", ".join(sorted(_LEGACY_FALLBACKS)))
    if aborted:
        print(f"RESULTADO: rodada seria ABORTADA (exit {EXIT_SELECTION_ABORTED}) — {aborted}")
        print("config.yaml/state/histórico seriam preservados; gateway não seria reiniciado.")
        return
    cur, new = _role_summary(current), _role_summary(proposed or {})
    print("Propostos (atual → proposto):")
    changed = 0
    for role in list(dict.fromkeys([*new, *cur])):
        a, b = cur.get(role, "—"), new.get(role, "—")
        changed += a != b
        print(f"  {'=' if a == b else '→'} {role:5} {a}" + ("" if a == b else f"  →  {b}"))
    print(f"RESULTADO: config.yaml {'SERIA ALTERADO (%d papéis)' % changed if changed else 'sem mudança'}; "
          "restart e warm-up não executados.")


def print_selection(
    title: str,
    main: Dict[str, Any],
    moa: Optional[Dict[str, Any]],
    fallbacks: List[Dict[str, Any]],
) -> None:

    print("\n" + "=" * 84)
    print(title)
    print("=" * 84)

    print_model("MAIN", main)
    print()
    print_model("MOA / REVIEW", moa)

    for index, fallback in enumerate(
        fallbacks,
        start=1,
    ):
        print()
        print_model(
            f"FALLBACK {index}",
            fallback,
        )

    print("\n" + "-" * 84)
    print("REGRA: nenhuma família de LLM pode se repetir.")
    print("REGRA: fallbacks possuem perfis funcionais diferentes.")
    print("-" * 84)


# =============================================================================
# STATE / HISTORY
# =============================================================================

def load_state() -> Dict[str, Any]:
    if not STATE_FILE.exists():
        return {}

    try:
        return json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )
    except Exception:
        logging.warning(
            "state.json inválido; iniciando novo estado."
        )
        return {}


def save_state(state: Dict[str, Any]) -> None:
    if _writes_blocked("state.json"):
        return
    STATE_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    _atomic_write_text(
        STATE_FILE,
        json.dumps(
            state,
            ensure_ascii=False,
            indent=2,
        ),
    )


def append_history(entry: Dict[str, Any]) -> None:
    if _writes_blocked("history.jsonl"):
        return
    STATE_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    with HISTORY_FILE.open(
        "a",
        encoding="utf-8",
    ) as handle:
        handle.write(
            json.dumps(
                entry,
                ensure_ascii=False,
            )
            + "\n"
        )


def serialize_model(
    model: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:

    if not model:
        return None

    return {
        "source": model["_source"],
        "provider": provider_for_config(model),
        "model": model["_model_id"],
        "family": model["_family"],
        "context": model["_context"],
        "capabilities": model["_caps"],
        "fallback_profile": model.get("_fallback_profile"),
        "fallback_label": model.get("_fallback_label"),
        "legacy_untested": bool(model.get("_legacy_untested")),  # V5.2.3
        "aa": model.get("_aa"),
    }


# =============================================================================
# MAIN
# =============================================================================

def run(args: argparse.Namespace) -> int:
    # R9 (V5.2.2): dry-run é read-only desde o primeiro I/O (inclusive o log).
    global READ_ONLY
    READ_ONLY = bool(args.dry_run)
    _PROBE_REJECTIONS.clear()
    _ROUND_REJECTED_FAMILIES.clear()
    _LEGACY_FALLBACKS.clear()
    global _MOA_REFS_WARNED
    _MOA_REFS_WARNED = False
    _SOURCE_FAILS.clear()
    _ROUND_DEAD_SOURCES.clear()
    _LAST_PROBE.clear()
    setup_logging(args.verbose)
    load_dotenv(ENV_FILE)

    logging.info(
        "=== Hermes Free Multi-Provider Selector ==="
    )

    # R1 (V5.2.2): --skip-probe gravaria modelos nunca sondados; só é aceito em dry-run.
    if args.skip_probe and not args.dry_run:
        logging.error("--skip-probe só é permitido com --dry-run (fail-closed): nada foi alterado.")
        return EXIT_USAGE

    # Carrega o tracker de confiabilidade (persistente): latência EMA + falhas
    # consecutivas por modelo, acumulados em execuções anteriores. Alimenta o
    # score (penalidade) e a quarentena. _REL é global p/ score_role consultar.
    global _REL
    _REL = load_reliability()

    models = collect_models()

    if not models:
        raise SelectionAborted(
            "Nenhuma LLM gratuita foi encontrada nas quatro fontes."
        )

    # Remove do pool os modelos em QUARENTENA (falharam REL_DEAD_FAILS vezes
    # seguidas). Não adianta manter na lista quem vive dando timeout.
    not_free = _load_not_free()
    if not_free:
        nf = [m for m in models if m["_model_id"] in not_free]
        models = [m for m in models if m["_model_id"] not in not_free]
        logging.info("Não-free (plano do provedor): %d excluídos: %s", len(nf),
                     ", ".join(sorted({m["_model_id"] for m in nf}))[:400])
    before = len(models)
    quarantined = [m for m in models if is_quarantined(_REL, m)]
    models = [m for m in models if not is_quarantined(_REL, m)]
    if quarantined:
        logging.info(
            "Quarentena: %d/%d modelos pulados por falhas consecutivas: %s",
            len(quarantined), before,
            ", ".join(sorted({m["_model_id"] for m in quarantined}))[:400],
        )

    if not models:
        raise SelectionAborted(
            "Todos os modelos elegíveis estão em quarentena por falhas repetidas."
        )

    # P1: grava catálogo auditável ANTES de qualquer seleção/alteração.
    # Anota benchmarks da Artificial Analysis (só nos modelos FREE já filtrados).
    global _AA_STATUS
    _AA_STATUS = aa_scores.annotate(models, STATE_DIR, read_only=READ_ONLY)
    logging.info(
        "Artificial Analysis: %s | origem=%s | %d/%d modelos free com benchmark",
        "ATIVO" if _AA_STATUS["used"] else "INATIVO (heurística)",
        _AA_STATUS["origin"], _AA_STATUS["matched"], _AA_STATUS["total"],
    )
    # BenchLM complementa a AA (opcional: falha não bloqueia). A auditoria passa a
    # contar a cobertura somada; a origem exigida continua sendo a da AA.
    blm = benchlm_scores.annotate(models, STATE_DIR, read_only=READ_ONLY)
    union = sum(1 for m in models if m.get("_aa"))
    logging.info(
        "BenchLM: %s | origem=%s | %d/%d com nota (%d sem AA) | cobertura somada %d/%d | %s",
        "ATIVO" if blm["used"] else "INATIVO", blm["origin"], blm["matched"],
        _AA_STATUS["total"], blm["added"], union, _AA_STATUS["total"],
        blm.get("attribution") or "",
    )
    _AA_STATUS = {**_AA_STATUS, "aa_matched": _AA_STATUS["matched"], "matched": union,
                  "used": union > 0, "benchlm": blm}
    write_catalog(models)
    blocked_reason = audit_gate(_AA_STATUS)
    if blocked_reason and not args.dry_run:
        raise AuditBlocked(blocked_reason)
    if blocked_reason:
        logging.warning("AUDITORIA: %s — numa execução real a seleção seria BLOQUEADA.",
                        blocked_reason)
    else:
        logging.info("AUDITORIA: OK (origem=%s, %d/%d com benchmark).",
                     _AA_STATUS["origin"], _AA_STATUS["matched"], _AA_STATUS["total"])

    # -------------------------------------------------------------------------
    # PRIMEIRA SELEÇÃO
    # -------------------------------------------------------------------------

    main_candidate = choose_main(models)

    if not main_candidate:
        raise SelectionAborted(
            "Não foi possível encontrar MAIN."
        )

    used_families = {
        main_candidate["_family"]
    }

    used_sources = {
        main_candidate["_source"]
    }

    moa_candidate = choose_moa(
        models,
        used_families,
        used_sources,
    )

    if moa_candidate:
        used_families.add(
            moa_candidate["_family"]
        )
        used_sources.add(
            moa_candidate["_source"]
        )

    fallback_candidates = choose_fallbacks(
        models,
        used_families,
        used_sources,
    )

    validate_final_selection(
        main_candidate,
        moa_candidate,
        fallback_candidates,
    )

    print_selection(
        "CANDIDATOS CALCULADOS",
        main_candidate,
        moa_candidate,
        fallback_candidates,
    )

    # -------------------------------------------------------------------------
    # CONFIG ATUAL
    # -------------------------------------------------------------------------

    config = load_config()

    current_main_id, current_main_provider = current_main(config)
    current_review_id, current_review_provider = current_review(config)

    current_main_model = find_current(
        models,
        current_main_id,
        current_main_provider,
    )

    current_review_model = find_current(
        models,
        current_review_id,
        current_review_provider,
    )

    # -------------------------------------------------------------------------
    # POLÍTICA DE TROCA MAIN
    # -------------------------------------------------------------------------

    if should_switch(
        current_main_model,
        main_candidate,
        "main",
        args.force,
    ):
        final_main = main_candidate
        logging.info(
            "MAIN: selecionado novo candidato."
        )
    else:
        final_main = current_main_model
        logging.info(
            "MAIN: mantendo modelo atual."
        )

    if final_main is None:
        final_main = main_candidate

    # -------------------------------------------------------------------------
    # MOA — precisa continuar diferente do MAIN
    # -------------------------------------------------------------------------

    if current_review_model:
        current_review_conflicts = (
            current_review_model["_family"]
            == final_main["_family"]
        )
    else:
        current_review_conflicts = False

    if (
        current_review_model
        and not current_review_conflicts
        and not should_switch(
            current_review_model,
            moa_candidate,
            "moa",
            args.force,
        )
    ):
        final_moa = current_review_model
        logging.info(
            "MOA: mantendo modelo atual."
        )
    else:
        final_moa = moa_candidate
        logging.info(
            "MOA: selecionado novo candidato."
        )

    # Se MAIN preservado mudou a combinação de famílias, recalcula.
    final_used_families = {
        final_main["_family"]
    }

    final_used_sources = {
        final_main["_source"]
    }

    if final_moa:
        if final_moa["_family"] in final_used_families:
            final_moa = choose_moa(
                models,
                final_used_families,
                final_used_sources,
            )

        if final_moa:
            final_used_families.add(
                final_moa["_family"]
            )
            final_used_sources.add(
                final_moa["_source"]
            )

    # -------------------------------------------------------------------------
    # FALLBACKS — sempre recalculados para manter complementaridade
    # -------------------------------------------------------------------------

    final_fallbacks = choose_fallbacks(
        models,
        final_used_families,
        final_used_sources,
    )

    # -------------------------------------------------------------------------
    # VALIDAÇÃO POR PROBE ANTES DE GRAVAR  (arquitetura: validar Free real)
    # Catálogo expõe metadados, não garante que o endpoint responde. Aqui cada
    # posição é sondada; se falhar (404/403/etc), a família entra na dead set e
    # a posição é re-selecionada. Evita gravar MAIN/MOA quebrado no config.
    # -------------------------------------------------------------------------

    dead_families: Set[str] = set()

    if not args.skip_probe:
        # R1 (V5.2.2) FAIL-CLOSED: só um candidato APROVADO no probe vira MAIN.
        # (V5.2.1: na 8ª reprovação o re-selecionado saía do laço sem probe.)
        approved_main: Optional[Dict[str, Any]] = None
        attempt = 0
        for _ in range(PROBE_MAX_ATTEMPTS * 4):  # teto de segurança (não-free não gasta tentativa)
            _LAST_PROBE.clear()
            if final_main.get("_source") not in _ROUND_DEAD_SOURCES and probe_ok(final_main):
                approved_main = final_main
                break
            if _counts_as_attempt():
                attempt += 1
                logging.warning(
                    "MAIN %s reprovado no probe (tentativa %d/%d).",
                    final_main["_model_id"], attempt, PROBE_MAX_ATTEMPTS,
                )
            else:
                logging.warning("MAIN %s não é free — descartado sem gastar tentativa.",
                                final_main["_model_id"])
            dead_families.add(final_main["_family"])
            if attempt >= PROBE_MAX_ATTEMPTS:
                break
            cand = choose_main(_alive(models, dead_families))
            if not cand:
                break
            final_main = cand
        if approved_main is None:
            raise SelectionAborted(
                f"nenhum MAIN aprovado no probe ({len(dead_families)} família(s) "
                f"reprovada(s)); configuração anterior preservada."
            )
        final_main = approved_main

        # MOA precisa responder e ser != MAIN. Mesmo fail-closed (V5.2.1 seguia sem
        # MoA dedicado e gravava aggregator = MAIN, ou um MOA nunca sondado).
        used = {final_main["_family"]}
        used_src = {final_main["_source"]}
        approved_moa: Optional[Dict[str, Any]] = None
        attempt = 0
        for _ in range(PROBE_MAX_ATTEMPTS * 4):  # teto de segurança (não-free não gasta tentativa)
            if not final_moa:
                break
            _LAST_PROBE.clear()
            if (final_moa["_family"] not in used
                    and final_moa["_family"] not in dead_families
                    and final_moa.get("_source") not in _ROUND_DEAD_SOURCES
                    and probe_ok(final_moa)):
                approved_moa = final_moa
                break
            if _counts_as_attempt():
                attempt += 1
                logging.warning(
                    "MOA %s reprovado no probe/conflito (tentativa %d/%d).",
                    final_moa["_model_id"], attempt, PROBE_MAX_ATTEMPTS,
                )
            else:
                logging.warning("MOA %s não é free — descartado sem gastar tentativa.",
                                final_moa["_model_id"])
            dead_families.add(final_moa["_family"])
            if attempt >= PROBE_MAX_ATTEMPTS:
                break
            final_moa = choose_moa(
                _alive(models, dead_families),
                used,
                used_src,
            )
        if approved_moa is None:
            raise SelectionAborted(
                "nenhum MOA aprovado no probe; configuração anterior preservada."
            )
        final_moa = approved_moa

        # Recompõe famílias/fontes usadas e revalida os fallbacks um a um.
        final_used_families = {final_main["_family"]}
        final_used_sources = {final_main["_source"]}
        if final_moa:
            final_used_families.add(final_moa["_family"])
            final_used_sources.add(final_moa["_source"])

        validated_fallbacks: List[Dict[str, Any]] = []
        for fb in final_fallbacks:
            if fb["_family"] in dead_families or fb.get("_source") in _ROUND_DEAD_SOURCES:
                continue
            # pula colisão com MAIN/MOA (re-seleção pode ter puxado uma família
            # que já está num fallback existente).
            if fb["_family"] in final_used_families:
                continue
            if probe_ok(fb):
                validated_fallbacks.append(fb)
                final_used_families.add(fb["_family"])
            else:
                logging.warning(
                    "FALLBACK %s falhou no probe; descartado.",
                    fb["_model_id"],
                )
                dead_families.add(fb["_family"])

        # Se perdeu fallbacks, tenta completar com novos candidatos vivos.
        if len(validated_fallbacks) < FALLBACK_COUNT:
            used_fam = set(final_used_families) | {
                f["_family"] for f in validated_fallbacks
            }
            used_src = set(final_used_sources) | {
                f["_source"] for f in validated_fallbacks
            }
            extra = choose_fallbacks(
                _alive(models, dead_families),
                used_fam,
                used_src,
            )
            for fb in extra:
                if len(validated_fallbacks) >= FALLBACK_COUNT:
                    break
                if fb["_family"] in used_fam or fb.get("_source") in _ROUND_DEAD_SOURCES:
                    continue
                if probe_ok(fb):
                    validated_fallbacks.append(fb)
                    used_fam.add(fb["_family"])

        final_fallbacks = validated_fallbacks

        # V5.2.3 (R1): zero fallbacks aprovados => aborta. Nunca troca a camada de fallback
        # existente por uma lista vazia (antes do backup e de qualquer gravação/restart).
        if FALLBACK_COUNT > 0 and not final_fallbacks:
            raise SelectionAborted(
                f"nenhum fallback aprovado no probe ({len(_ROUND_REJECTED_FAMILIES)} família(s) "
                f"reprovada(s) na rodada); configuração anterior preservada."
            )
        # Vagas restantes: fallbacks legados não testados e não reprovados (regra aprovada).
        if len(final_fallbacks) < FALLBACK_COUNT:
            taken = set(final_used_families) | {f["_family"] for f in final_fallbacks}
            final_fallbacks = final_fallbacks + preserve_legacy_fallbacks(
                config, models, taken, set(_ROUND_REJECTED_FAMILIES),
                FALLBACK_COUNT - len(final_fallbacks),
            )
            logging.info("Fallbacks: %d aprovado(s) no probe + %d legado(s) não testado(s) (de %d).",
                         len(validated_fallbacks), len(final_fallbacks) - len(validated_fallbacks),
                         FALLBACK_COUNT)

    # -------------------------------------------------------------------------
    # MOA REFERENCE MODELS — v4 é o único escritor (substitui update_models.py).
    # V5.2.2 (R3): famílias distintas de MAIN, aggregator E fallbacks — nenhum papel
    # repete outro. Pool insuficiente => menos refs (nunca duplicata).
    # -------------------------------------------------------------------------
    final_moa_refs: List[Dict[str, Any]] = []
    if MOA_REFERENCE_COUNT > 0:
        ref_dead: Set[str] = set(dead_families)
        ref_used_fam = {final_main["_family"]} | {f["_family"] for f in final_fallbacks}
        ref_used_src = {final_main["_source"]}
        if final_moa:
            ref_used_fam.add(final_moa["_family"])
            ref_used_src.add(final_moa["_source"])
        for _ in range(6):
            need = MOA_REFERENCE_COUNT - len(final_moa_refs)
            if need <= 0:
                break
            pool = _alive(models, ref_dead)
            cands = choose_moa_references(
                pool,
                ref_used_fam | {r["_family"] for r in final_moa_refs},
                ref_used_src | {r["_source"] for r in final_moa_refs},
                count=need,
                used_vendors={_vendor(final_main)}
                | ({_vendor(final_moa)} if final_moa else set())
                | {_vendor(r) for r in final_moa_refs},
            )
            if not cands:
                break
            for ref in cands:
                if args.skip_probe or probe_ok(ref):
                    final_moa_refs.append(ref)
                else:
                    logging.warning(
                        "MOA_REF %s falhou no probe; re-selecionando.",
                        ref["_model_id"],
                    )
                    ref_dead.add(ref["_family"])
                    _ROUND_REJECTED_FAMILIES.add(ref["_family"])
        if len(final_moa_refs) < MOA_REFERENCE_COUNT:
            logging.warning(
                "MoA: só %d/%d reference models válidos e exclusivos "
                "(pool: %d famílias livres após MAIN/MOA/fallbacks).",
                len(final_moa_refs), MOA_REFERENCE_COUNT,
                len({m["_family"] for m in models} - ref_used_fam - ref_dead),
            )
        for i, ref in enumerate(final_moa_refs, 1):
            logging.info(
                "MOA_REF%d: %s (%s) score=%.1f",
                i, ref["_model_id"], ref["_source"], score_role(ref, "moa"),
            )

    validate_final_selection(
        final_main,
        final_moa,
        final_fallbacks,
        final_moa_refs,
    )

    not_free_reason = free_gate(args.skip_probe, final_main, final_moa,
                                *final_fallbacks, *final_moa_refs)
    if not_free_reason and not args.dry_run:
        raise AuditBlocked(f"filtro free: {not_free_reason}")
    if not_free_reason:
        logging.warning("FILTRO FREE: %s — numa execução real seria BLOQUEADO.", not_free_reason)
    else:
        logging.info("FILTRO FREE: OK — todos os modelos escolhidos são free e responderam.")

    print_selection(
        "SELEÇÃO FINAL",
        final_main,
        final_moa,
        final_fallbacks,
    )

    # -------------------------------------------------------------------------
    # CONFIG PROPOSTO (calculado também em dry-run, para o relatório/diff)
    # -------------------------------------------------------------------------

    new_config = apply_config(
        config,
        final_main,
        final_moa,
        final_fallbacks,
        final_moa_refs,
    )
    if not final_moa_refs:
        # apply_config preserva as refs antigas: R3 remove as que repetem outro papel.
        kept = filter_preserved_refs(new_config, models, set(_ROUND_REJECTED_FAMILIES))
        logging.warning("MoA: nenhuma ref nova; %d ref(s) preservada(s) exclusiva(s).", kept)
        warn_empty_moa_references(kept)
    else:
        warn_empty_moa_references(len(final_moa_refs))
    # R3: invariante sobre o que SERIA gravado (MAIN/MOA/REF/FB).
    assert_role_exclusivity(new_config, models)

    # Validação YAML antes de qualquer alteração.
    yaml.safe_dump(
        new_config,
        allow_unicode=True,
        sort_keys=False,
    )

    # -------------------------------------------------------------------------
    # DRY RUN — R9: nada gravado; relatório no terminal
    # -------------------------------------------------------------------------

    if args.dry_run:
        print_dry_run_report(config, new_config)
        logging.info(
            "DRY-RUN: nenhum arquivo foi alterado (config, state, catálogo, histórico, backups)."
        )
        return 0

    backup = backup_config()

    try:
        atomic_write_yaml(
            CONFIG_FILE,
            new_config,
        )
    except Exception:
        logging.exception(
            "Falha na gravação; restaurando backup."
        )
        shutil.copy2(
            backup,
            CONFIG_FILE,
        )
        raise

    logging.info(
        "config.yaml atualizado."
    )
    logging.info(
        "Backup criado: %s",
        backup,
    )

    # -------------------------------------------------------------------------
    # P4 — RESTART + WARM-UP (apenas fora de dry-run)
    # -------------------------------------------------------------------------

    warmup_results: List[Dict[str, Any]] = []
    gateway_active: Optional[bool] = None

    if not args.dry_run and not args.no_restart and not _can_restart_gateway():
        # Windows/macOS/sem systemd: o gateway relê config.yaml a cada mensagem;
        # sem restart só as sessões já abertas mantêm o modelo anterior.
        logging.info(
            "Sem systemctl --user (ou HERMES_GATEWAY_RESTART=0): restart pulado; "
            "o gateway relê config.yaml a cada mensagem. Opcional: hermes gateway restart."
        )
        warmup_results = run_warmups(final_main, final_moa, final_fallbacks)
    elif not args.dry_run and not args.no_restart:
        unit = gateway_unit_name()
        if args.cron_mode:
            # Modo cron: roda DENTRO do gateway. Warm-up ANTES (testa endpoints
            # direto), depois restart --no-block (não espera active p/ não se matar).
            warmup_results = run_warmups(final_main, final_moa, final_fallbacks)
            gateway_active = restart_gateway(unit, no_block=True)
        else:
            gateway_active = restart_gateway(unit)
            if gateway_active:
                logging.info("Gateway ativo — iniciando warm-up dos modelos.")
            else:
                logging.warning(
                    "Gateway não confirmou 'active'; warm-up roda mesmo assim "
                    "(testa os endpoints diretamente)."
                )
            warmup_results = run_warmups(final_main, final_moa, final_fallbacks)
    elif not args.dry_run and args.no_restart:
        logging.info("--no-restart: config gravado, gateway NÃO reiniciado.")
        warmup_results = run_warmups(final_main, final_moa, final_fallbacks)

    # -------------------------------------------------------------------------
    # HISTORY
    # -------------------------------------------------------------------------

    timestamp = dt.datetime.now(
        dt.timezone.utc
    ).isoformat()

    entry = {
        "timestamp": timestamp,
        "dry_run": args.dry_run,
        "audit": {k: _AA_STATUS.get(k) for k in ("origin", "aa_matched", "matched", "total",
                                                   "dataset")}
                 | {"benchlm": {k: (_AA_STATUS.get("benchlm") or {}).get(k)
                                for k in ("origin", "matched", "added", "generatedAt")}},
        "sources_seen": sorted(
            {
                model["_source"]
                for model in models
            }
        ),
        "eligible_count": len(models),
        "gateway_active": gateway_active,
        "main": serialize_model(final_main),
        "moa": serialize_model(final_moa),
        "moa_references": [serialize_model(r) for r in final_moa_refs],
        "fallbacks": [
            serialize_model(item)
            for item in final_fallbacks
        ],
        "warmup": warmup_results,
    }

    append_history(entry)

    state = {
        "updated_at": timestamp,
        "gateway_active": gateway_active,
        "main": serialize_model(final_main),
        "moa": serialize_model(final_moa),
        "moa_references": [serialize_model(r) for r in final_moa_refs],
        "fallbacks": [
            serialize_model(item)
            for item in final_fallbacks
        ],
        "warmup": warmup_results,
    }

    save_state(state)

    # Persiste o tracker de confiabilidade (latência EMA + falhas) para a próxima
    # execução penalizar/quarentenar quem andou lento ou falhando.
    save_reliability(_REL)

    logging.info(
        "Estado salvo em %s",
        STATE_FILE,
    )

    logging.info(
        "Histórico salvo em %s",
        HISTORY_FILE,
    )

    return 0


# =============================================================================
# P4 — RESTART DO GATEWAY + WARM-UP
# =============================================================================

def _can_restart_gateway() -> bool:
    """Restart via systemd só em Linux com systemctl no PATH e sem opt-out."""
    if os.environ.get("HERMES_GATEWAY_RESTART", "1") == "0":
        return False
    return sys.platform.startswith("linux") and shutil.which("systemctl") is not None


def gateway_unit_name() -> str:
    """Serviço systemd do gateway que SERVE este perfil.

    Ordem: env HERMES_GATEWAY_UNIT > hermes-gateway-<perfil>.service se ATIVO >
    hermes-gateway.service (host multiplex, serve todos os perfis). Nunca reinicia
    um unit standalone inativo/desabilitado (Restart=always + exit 75 = loop).
    """
    env_unit = os.environ.get("HERMES_GATEWAY_UNIT")
    if env_unit:
        return env_unit

    # Se um gateway standalone do perfil estiver ATIVO, use-o; senão, o host.
    if HERMES_HOME.parent.name == "profiles":
        standalone = f"hermes-gateway-{HERMES_HOME.name}.service"
        try:
            chk = subprocess.run(
                ["systemctl", "--user", "is-active", standalone],
                capture_output=True, text=True, timeout=10,
            )
            if (chk.stdout or "").strip() == "active":
                return standalone
        except (OSError, subprocess.TimeoutExpired):
            pass

    # Host gateway multiplex (serve todos os perfis).
    return "hermes-gateway.service"


def restart_gateway(unit: str, wait_active_s: int = 60, no_block: bool = False) -> bool:
    """Reinicia o gateway e espera ficar 'active'. Retorna True se ativo.

    no_block=True (modo cron): usa systemctl --no-block e NÃO espera 'active'.
    Necessário quando o chamador roda DENTRO do próprio gateway (o cron ticker):
    esperar o active mataria o processo que está executando este script.
    """
    logging.info("Reiniciando %s %s...", unit, "(--no-block) " if no_block else "")
    cmd = ["systemctl", "--user"]
    if no_block:
        cmd.append("--no-block")
    cmd += ["restart", unit]
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=wait_active_s,
        )
        if r.returncode != 0:
            logging.error(
                "Falha ao reiniciar %s: rc=%s %s",
                unit, r.returncode, (r.stderr or "").strip()[:300],
            )
            return False
    except (OSError, subprocess.TimeoutExpired) as exc:
        logging.error("Erro no restart de %s: %r", unit, exc)
        return False

    if no_block:
        logging.info("Restart de %s enfileirado (--no-block).", unit)
        return True

    # Espera o estado active (poll a cada 2s).
    deadline = time.monotonic() + wait_active_s
    while time.monotonic() < deadline:
        try:
            chk = subprocess.run(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True, text=True, timeout=10,
            )
            state = (chk.stdout or "").strip()
            if state == "active":
                logging.info("%s está active.", unit)
                return True
            if state in ("failed", "inactive"):
                logging.error("%s entrou em estado '%s'.", unit, state)
                return False
        except (OSError, subprocess.TimeoutExpired):
            pass
        time.sleep(2)

    logging.warning("%s não ficou active dentro de %ss.", unit, wait_active_s)
    return False


def _resolve_key(model: Dict[str, Any]) -> Optional[str]:
    """Chave de API para o warm-up conforme a fonte do modelo."""
    source = model["_source"]
    if source == "openrouter":
        return env_first("OPENROUTER_API_KEY")
    if source == "nvidia":
        return env_first("NVIDIA_API_KEY")
    if source == "nous":
        return env_first("NOUS_API_KEY", "NOUS_PORTAL_API_KEY", "NOUS_TOKEN")
    if source == "cloudflare":
        return env_first("CLOUDFLARE_API_TOKEN")
    if source == "google":
        return google_key()
    if source == "openai-codex":
        cred = _codex_token()
        return cred[0] if cred else None
    return None


# Google free tier = ~20 req/dia por modelo: o warm-up reaproveita o probe da
# mesma execução em vez de gastar outra requisição da cota.
_PROBE_CACHE: Dict[str, Dict[str, Any]] = {}
# Modelos que responderam ao probe NESTA execução (free_gate exige isso de cada escrita).
_PROBE_PASSED: Set[str] = set()


def free_gate(skip_probe: bool, *models: Optional[Dict[str, Any]]) -> Optional[str]:
    """Última verificação antes de gravar: todo modelo escrito no config precisa ter
    regra de free conhecida E ter respondido ao probe nesta execução (o probe é o
    que detecta pago: Google 429 'limit: 0', Cloudflare 5035). Motivo ou None."""
    if skip_probe:
        return "--skip-probe: sem probe não há como confirmar que os modelos são free"
    for m in models:
        if not m:
            continue
        mid = m["_model_id"]
        if _free_reason(m) == "unknown":
            return f"{mid}: fonte sem regra de free ({m.get('_source')})"
        if mid not in _PROBE_PASSED:
            return f"{mid}: não passou no probe nesta execução (free não confirmado)"
    return None

# V5.2.2 (R9): reprovações desta rodada (modelo, fonte, motivo) para o relatório.
_PROBE_REJECTIONS: List[Dict[str, Any]] = []
# V5.2.3 (R1): famílias reprovadas em QUALQUER probe desta rodada (429, 402, 5xx, timeout,
# conexão, 200 inválido, exceção, sem credencial...). Nunca são preservadas como legado.
_ROUND_REJECTED_FAMILIES: Set[str] = set()
# V5.2.3 (R1): modelos (nome no config) de fallbacks legados preservados SEM probe nesta rodada.
_LEGACY_FALLBACKS: Set[str] = set()
# V5.2.5: disjuntor por fonte (ver SOURCE_FAIL_LIMIT) e resultado do último probe.
_SOURCE_FAILS: Dict[str, int] = {}
_ROUND_DEAD_SOURCES: Set[str] = set()
_LAST_PROBE: Dict[str, Any] = {}


def _alive(models: List[Dict[str, Any]], dead_families: Set[str]) -> List[Dict[str, Any]]:
    """Candidatos para re-seleção: fora das famílias reprovadas e das fontes desligadas."""
    return [m for m in models
            if m["_family"] not in dead_families and m.get("_source") not in _ROUND_DEAD_SOURCES]


def _counts_as_attempt() -> bool:
    """Reprovação por 'não é free' não gasta tentativa do papel."""
    return not _LAST_PROBE.get("not_free")


def _short(value: Any, n: int = 120) -> str:
    text = value.get("message") or value if isinstance(value, dict) else value
    return str(text)[:n]


def _has_text(value: Any, _depth: int = 0) -> bool:
    """Conteúdo utilizável (não basta o campo existir): str não vazia, lista de partes, ou
    blocos com text/thinking/summary/content/refusal — inclusive aninhados (V5.2.3: blocos
    `thinking` da DeepSeek, `thinking` em array da Mistral, `reasoning_details` da OpenRouter)."""
    if _depth > 4:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(_has_text(p, _depth + 1) for p in value)
    if isinstance(value, dict):
        return any(_has_text(value.get(k), _depth + 1)
                   for k in ("text", "thinking", "summary", "content", "refusal"))
    return False


def validate_chat_completion(raw: bytes) -> Tuple[bool, str]:
    """R2 (V5.2.2): valida o corpo de um HTTP 200 de POST /chat/completions.

    Formato único efetivamente usado pelo probe: OpenAI chat.completion — OpenRouter,
    Nous, Cloudflare (/ai/v1), NVIDIA NIM e Google (/v1beta/openai). O Codex não faz
    ping (cota via /wham/usage) e não passa aqui. Retorna (ok, motivo)."""
    if not raw or not raw.strip():
        return False, "corpo vazio"
    if len(raw) > PROBE_MAX_BODY:
        return False, f"corpo maior que {PROBE_MAX_BODY} bytes"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False, "JSON inválido"
    if not isinstance(data, dict):
        return False, "JSON não é objeto"
    if data.get("error"):
        return False, f"erro dentro de HTTP 200: {_short(data['error'])}"
    if data.get("success") is False or data.get("errors"):
        return False, f"erro dentro de HTTP 200 (envelope Cloudflare): {_short(data.get('errors'))}"
    obj = data.get("object")
    if obj is not None and obj != "chat.completion":
        return False, f"objeto incompatível com /chat/completions: {_short(obj, 40)}"
    choices = data.get("choices")
    if "detail" in data and not choices:
        return False, f"erro dentro de HTTP 200: {_short(data['detail'])}"
    if not isinstance(choices, list) or not choices:
        return False, "sem choices"
    c0 = choices[0]
    if not isinstance(c0, dict):
        return False, "choice não é objeto"
    if c0.get("error") or c0.get("finish_reason") == "error":
        return False, f"erro no choice: {_short(c0.get('error') or 'finish_reason=error')}"
    msg = c0.get("message")
    if not isinstance(msg, dict):
        return False, "choice sem message (formato incompatível)"
    # V5.2.3: reasoning_details (OpenRouter) e refusal (recusa = endpoint e modelo funcionando).
    for field in ("content", "reasoning_content", "reasoning", "reasoning_details", "refusal"):
        if _has_text(msg.get(field)):
            return True, field
    if isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
        return True, "tool_calls"
    if c0.get("finish_reason") == "length":
        # Modelo de raciocínio truncado por max_tokens=8. V5.2.3: sem usage => aceito (a
        # ausência de usage não invalida); com usage, reprova só se ele DECLARA 0 tokens.
        usage = data.get("usage")
        if not isinstance(usage, dict):
            return True, "finish_reason=length (sem usage)"
        details = usage.get("completion_tokens_details")
        counts = [usage.get("completion_tokens"),
                  details.get("reasoning_tokens") if isinstance(details, dict) else None]
        counts = [c for c in counts if isinstance(c, int) and not isinstance(c, bool)]
        if not counts:
            return True, "finish_reason=length (usage sem contagem)"
        if sum(c for c in counts if c > 0) > 0:
            return True, "finish_reason=length com tokens gerados"
        # B1 fix: também aceitar se total_tokens > prompt_tokens (evidência de geração)
        total = usage.get("total_tokens")
        prompt = usage.get("prompt_tokens")
        if isinstance(total, int) and isinstance(prompt, int) and total > prompt:
            return True, "finish_reason=length (total_tokens > prompt_tokens)"
        return False, "finish_reason=length com usage declarando 0 tokens"
    return False, "sem conteúdo inferencial"


def warmup_model(
    label: str,
    model: Optional[Dict[str, Any]],
    timeout_s: int = 40,
) -> Dict[str, Any]:
    """Faz um ping real /chat/completions e mede latência. Não falha o script:
    registra status + ms para auditoria."""
    if not model:
        return {"label": label, "ok": False, "reason": "sem modelo"}

    entry = config_entry(model)
    key = _resolve_key(model)
    result: Dict[str, Any] = {
        "label": label,
        "model": entry["model"],
        "provider": entry["provider"],
        "source": model["_source"],
    }

    if not key:
        result.update(ok=False, reason="sem credencial")
        logging.warning("Warm-up %s (%s): sem credencial.", label, entry["model"])
        return result

    if model["_source"] == "openai-codex":
        # Responses API + cota mensal minúscula: não gasta requisição de chat.
        # A cota foi conferida no /wham/usage durante a coleta do catálogo.
        result.update(ok=True, http_status=200, latency_ms=None, reason="cota ok via /wham/usage")
        logging.info("%s (%s): sem ping — cota conferida via /wham/usage (%s%% usada).",
                     label, entry["model"], _CODEX_STATUS.get("used_percent"))
        return result

    if model["_source"] == "google" and model["_model_id"] in _PROBE_CACHE:
        cached = dict(_PROBE_CACHE[model["_model_id"]], label=label, cached=True)
        logging.info("%s (%s): reaproveita probe (HTTP %s), poupa cota Google.",
                     label, entry["model"], cached.get("http_status"))
        return cached

    base = GOOGLE_OPENAI_BASE if model["_source"] == "google" else entry["base_url"]
    url = base.rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": entry["model"],
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Hermes-Free-MultiProvider-Selector/4.0",
        },
        method="POST",
    )

    start = time.monotonic()
    raw_body = b""
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = resp.status
            # R2: lê no máximo PROBE_MAX_BODY+1 bytes (detecta excesso sem consumir tudo).
            raw_body = resp.read(PROBE_MAX_BODY + 1) or b""
    except urllib.error.HTTPError as exc:
        status = exc.code  # 429 = existe/no ar, só limitado
        try:
            err_body = exc.read(2048).decode("utf-8", "replace")
        except Exception:
            err_body = ""
        # Cloudflare: 403 code 5035 "not available on the Workers Free plan" =
        # modelo PAGO para esta conta -> exclui do pool de forma persistente.
        if "Workers Free plan" in err_body or '"code":5035' in err_body:
            mark_not_free(model, "cloudflare: indisponível no Workers Free plan")
        # Cloudflare: 429 code 4006 "used up your daily free allocation of
        # 10,000 neurons" = cota DIÁRIA da CONTA esgotada (vale para todos os
        # modelos @cf). Não é "modelo no ar": o Hermes em runtime faria backoff
        # inútil no mesmo backend. Trata como quota_exhausted (não conta falha,
        # não entra em quarentena) para a próxima execução re-testar quando a
        # cota zerar (reset diário UTC).
        if model["_source"] == "cloudflare" and status == 429 and (
            '"code":4006' in err_body.replace(" ", "")
            or "daily free allocation" in err_body
        ):
            # Early return: para CF um 429/4006 NÃO é "modelo no ar" — é a
            # cota da conta. ok=False descarta o candidato na re-seleção.
            result.update(
                ok=False,
                http_status=status,
                latency_ms=round((time.monotonic() - start) * 1000),
                quota_exhausted=True,
                reason="cloudflare: cota diária de neurons esgotada (code 4006)",
            )
            logging.warning(
                "Warm-up %s (%s): Cloudflare code 4006 — cota diária da conta esgotada.",
                label, entry["model"],
            )
            return result
        # Google: 429 "limit: 0" = modelo fora do free tier desta chave (pago).
        # 429 com limite > 0 = cota diária gasta: não seleciona agora, re-testa
        # na próxima execução (a cota zera todo dia). Nos dois casos ok=False
        # (V5.2: a V4 devolvia ok=True e podia GRAVAR um MAIN pago/sem cota —
        # com not_free momentâneo isso se repetia a cada rodada). Não soma falha.
        if model["_source"] == "google" and status == 429:
            not_free = "limit: 0" in err_body or '"limit": 0' in err_body
            if not_free:
                mark_not_free(model, "google: fora do free tier (limit 0)")
            result.update(
                ok=False,
                http_status=status,
                latency_ms=round((time.monotonic() - start) * 1000),
                quota_exhausted=True,
                not_free=not_free,
                reason=("google: fora do free tier (limit 0)" if not_free
                        else "google: cota diária esgotada (429)"),
            )
            if label == "probe":
                _PROBE_CACHE[model["_model_id"]] = dict(result)
            logging.warning("Warm-up %s (%s): %s — descartado nesta rodada.",
                            label, entry["model"], result["reason"])
            return result
    except Exception as exc:
        result.update(
            ok=False, reason=f"erro: {type(exc).__name__}",
            latency_ms=round((time.monotonic() - start) * 1000),
        )
        logging.warning("Warm-up %s (%s): %s", label, entry["model"], exc)
        return result

    latency_ms = round((time.monotonic() - start) * 1000)
    # HTTP 429 NÃO é prova de disponibilidade. Após os branches de cota terem
    # retornado (CF 4006) ou marcado quota_exhausted (Google limit:0), qualquer
    # outro 429 é capacidade upstream / rate-limit real: conta como FALHA para a
    # quarentena (não como "existe, só limitado"). Só mantemos ok=True para 429 já
    # classificado como quota_exhausted, que não soma falha em reliability.json.
    is_quota_429 = bool(result.get("quota_exhausted"))
    if status == 429 and not is_quota_429:
        result["upstream_rate_limit"] = True
        ok = False
    else:
        ok = status == 200 or (status == 429 and is_quota_429)
    if ok and status == 200:
        # R2 (V5.2.2): HTTP 200 só aprova com corpo de inferência válido.
        valid, why = validate_chat_completion(raw_body)
        if not valid:
            ok = False
            result["invalid_body"] = True
            result["reason"] = f"HTTP 200 com corpo inválido: {why}"
            logging.warning("Warm-up %s (%s): %s", label, entry["model"], result["reason"])
    result.update(ok=ok, http_status=status, latency_ms=latency_ms)
    if model["_source"] == "google" and label == "probe":
        _PROBE_CACHE[model["_model_id"]] = dict(result)
    logging.info(
        "Warm-up %s (%s): HTTP %s em %dms %s",
        label, entry["model"], status, latency_ms, "OK" if ok else "FALHOU",
    )
    return result


def run_warmups(
    main: Dict[str, Any],
    moa: Optional[Dict[str, Any]],
    fallbacks: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Testa MAIN, MOA, F1..Fn e retorna os resultados para auditoria.
    Também alimenta o tracker de confiabilidade com latência/falha de cada um.
    quota_exhausted (cota diária: Google 429, Cloudflare 4006) não soma falha."""
    results: List[Dict[str, Any]] = []
    for label, m in [("MAIN", main), ("MOA", moa)]:
        r = warmup_model(label, m)
        if m and not r.get("quota_exhausted"):
            record_reliability(_REL, m, ok=bool(r.get("ok")), latency_ms=r.get("latency_ms"))
        results.append(r)
    for i, fb in enumerate(fallbacks, start=1):
        r = warmup_model(f"FALLBACK {i}", fb)
        if not r.get("quota_exhausted"):
            record_reliability(_REL, fb, ok=bool(r.get("ok")), latency_ms=r.get("latency_ms"))
        results.append(r)
    return results


def probe_ok(model: Optional[Dict[str, Any]]) -> bool:
    """Probe real do endpoint ANTES de gravar: True se HTTP 200. Um 429 NÃO é
    mais considerado ok de seleção: após os branches de cota (CF 4006, Google
    limit:0), qualquer outro 429 é capacidade upstream/rate-limit real e conta
    como FALHA (ok=False) → penaliza/quarentena via record_reliability. Só o
    429 classificado como quota_exhausted não acumula falha."""
    if not model:
        return False
    # Google: thinking model + free tier pode passar de 15s.
    try:
        res = warmup_model("probe", model, timeout_s=30 if model["_source"] == "google" else 15)
    except Exception as exc:  # R1 (V5.2.2): exceção inesperada = reprovação (fail-closed)
        logging.warning("Probe %s: exceção %s — reprovado.", model.get("_model_id"), type(exc).__name__)
        res = {"ok": False, "reason": f"exceção no probe: {type(exc).__name__}"}
    ok = bool(res.get("ok"))
    _LAST_PROBE.clear()
    _LAST_PROBE.update(res)
    src = model.get("_source")
    if not ok and not res.get("not_free") and src in BREAKER_SOURCES and src not in _ROUND_DEAD_SOURCES:
        _SOURCE_FAILS[src] = _SOURCE_FAILS.get(src, 0) + 1
        if _SOURCE_FAILS[src] >= SOURCE_FAIL_LIMIT:
            _ROUND_DEAD_SOURCES.add(src)
            logging.warning("Fonte %s desligada nesta rodada (%d falhas reais no probe) — "
                            "seguindo com outros provedores.", src, _SOURCE_FAILS[src])
    if not ok:
        _ROUND_REJECTED_FAMILIES.add(model["_family"])
        _PROBE_REJECTIONS.append({
            "model": model.get("_model_id"), "source": model.get("_source"),
            "reason": res.get("reason") or f"HTTP {res.get('http_status')}",
        })
    else:
        _PROBE_PASSED.add(model["_model_id"])
    # Cota diária gasta não é falha do modelo: não acumula rumo à quarentena.
    if not res.get("quota_exhausted"):
        record_reliability(_REL, model, ok=ok, latency_ms=res.get("latency_ms"))
    return ok


# =============================================================================
# CLI
# =============================================================================

# =============================================================================
# SELEÇÃO V5.1 (por papel)
# =============================================================================
# Portado 1:1 de hermes-free-model-selector-v5.1.py. Na antiga "V5 integrated"
# estas funções rodavam no namespace do módulo V5.1, com as globais DELE; por isso
# as constantes que diferem da V4 ficam prefixadas _V51_ (SOURCE_BONUS da V5.1 !=
# SOURCE_BONUS da V4, usado pelo restante da infraestrutura). MIN_CONTEXT,
# FALLBACK_COUNT, FALLBACK_PROFILES e AA_MISSING_PENALTY são idênticos nas duas.
# Os rebinds no fim da seção substituem as funções de seleção da V4.

_V51_SOURCE_BONUS = {
    "openrouter": 0.0,
    "nvidia": 2.0,
    "nous": 1.5,
    "cloudflare": 1.0,
    "google": 0.5,
    "openai-codex": 0.0,
}

_V51_ROLE_WEIGHTS = {
    "main": 1.0,
    "moa": 0.9,
    "fallback1": 0.8,
    "fallback2": 0.75,
    "fallback3": 0.7,
}

_V51_PROVIDER_DIVERSITY = {
    "enabled": True,
    "max_same_provider": 2,
    "diversity_bonus": 3.0,
    "penalty_same_provider": 2.0,
    "prefer_new_providers": True,
    "min_providers": 2,
}


def _v51_score_role(model: Dict[str, Any], role: str) -> float:
    """Score por papel da V5.1 (_score_role_v5_enhanced)."""
    caps = model.get("_caps") or {}
    if role == "main":
        base_score = (
            caps.get("coding", 0.0) * 0.28
            + caps.get("agentic", 0.0) * 0.24
            + caps.get("reasoning", 0.0) * 0.20
            + caps.get("tools", 0.0) * 0.16
            + caps.get("long_context", 0.0) * 0.07
            + caps.get("general", 0.0) * 0.05
        )
    elif role == "moa":
        base_score = (
            caps.get("reasoning", 0.0) * 0.44
            + caps.get("coding", 0.0) * 0.14
            + caps.get("agentic", 0.0) * 0.15
            + caps.get("tools", 0.0) * 0.10
            + caps.get("long_context", 0.0) * 0.12
            + caps.get("general", 0.0) * 0.05
        )
    elif role in caps:
        base_score = caps.get(role, 0.0)
    else:
        base_score = model.get("capabilities", {}).get(role, 0.0)

    weighted_score = base_score * _V51_ROLE_WEIGHTS.get(role, 1.0)

    context_bonus = 0.0
    if model.get("_caps", {}).get("long_context", 0) >= MIN_CONTEXT:
        context_bonus = 5.0

    source_bonus = _V51_SOURCE_BONUS.get(model.get("_source", ""), 0.0)

    diversity_bonus = 0.0
    if _V51_PROVIDER_DIVERSITY["enabled"]:
        diversity_bonus = _V51_PROVIDER_DIVERSITY["diversity_bonus"]

    return weighted_score + context_bonus + source_bonus + diversity_bonus


def _v51_group_by_family(models: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for model in models:
        groups.setdefault(model.get("_family", "unknown"), []).append(model)
    return groups


def _v51_best_route_for_family(
    routes: List[Dict[str, Any]],
    role: str,
    used_sources: Optional[Set[str]] = None,
) -> Optional[Dict[str, Any]]:
    if not routes:
        return None
    used_sources = used_sources or set()

    def route_score(route: Dict[str, Any]) -> float:
        score = route.get("_role_score", 0)
        if route.get("_caps", {}).get("long_context", 0) >= MIN_CONTEXT:
            score += 5.0
        if route.get("_source", "") not in used_sources and _V51_PROVIDER_DIVERSITY["enabled"]:
            score += 3.0
        return score

    return max(routes, key=route_score)


def _v51_family_candidates(
    models: List[Dict[str, Any]],
    role: str,
    used_families: Set[str],
    used_sources: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    result = []
    for family, routes in _v51_group_by_family(models).items():
        if family in used_families:
            continue
        best_route = _v51_best_route_for_family(routes, role, used_sources=used_sources)
        if best_route:
            candidate = copy.deepcopy(best_route)
            candidate["_role_score"] = _v51_score_role(candidate, role)
            result.append(candidate)
    return result


def _v51_choose_main(models: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    candidates = _v51_family_candidates(models, "main", used_families=set(), used_sources=set())
    if not candidates:
        logging.warning("No MAIN candidates available")
        return None

    def main_selection_key(model: Dict[str, Any]) -> float:
        main_score = model["_role_score"] * _V51_ROLE_WEIGHTS["main"]
        source_bonus = _V51_SOURCE_BONUS.get(model.get("_source", ""), 0.0)
        diversity_bonus = 0.0
        if _V51_PROVIDER_DIVERSITY["enabled"] and model.get("_source"):
            diversity_bonus = _V51_PROVIDER_DIVERSITY["diversity_bonus"]
        return main_score + source_bonus + diversity_bonus

    selected = max(candidates, key=main_selection_key)
    logging.info(f"MAIN selected: {selected['_model_id']} "
                 f"(score={selected['_role_score']}, source={selected['_source']})")
    return selected


def _v51_unused_source_candidates(
    models: List[Dict[str, Any]],
    role: str,
    used_families: Set[str],
    used_sources: Set[str],
) -> List[Dict[str, Any]]:
    fresh = [m for m in models if m["_source"] not in used_sources]
    return (
        _v51_family_candidates(fresh, role, used_families, used_sources)
        or _v51_family_candidates(models, role, used_families, used_sources)
    )


def _v51_choose_moa(
    models: List[Dict[str, Any]],
    used_families: Set[str],
    used_sources: Set[str],
) -> Optional[Dict[str, Any]]:
    candidates = _v51_unused_source_candidates(models, "moa", used_families, used_sources)
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda m: m["_role_score"] + (4 if m["_source"] not in used_sources else 0),
    )


def _v51_capability_distance(a: Dict[str, float], b: Dict[str, float]) -> float:
    keys = ("coding", "reasoning", "agentic", "tools", "long_context", "general")
    return sum(abs(a.get(k, 0.0) - b.get(k, 0.0)) for k in keys) / len(keys)


def _v51_fallback_score(
    model: Dict[str, Any],
    profile: str,
    selected: List[Dict[str, Any]],
    used_sources: Set[str],
) -> float:
    # Na V5.1, score_role (do módulo dela) = enhanced - AA_MISSING_PENALTY.
    base = _v51_score_role(model, profile) - AA_MISSING_PENALTY
    if model["_source"] not in used_sources:
        base += 5
    if not selected:
        return base
    caps = model["_caps"]
    redundancy = 0.0
    for previous in selected:
        redundancy += 100 - _v51_capability_distance(caps, previous["_caps"])
    redundancy /= len(selected)
    base -= redundancy * 0.10
    return base


def _v51_choose_fallbacks(
    models: List[Dict[str, Any]],
    used_families: Set[str],
    used_sources: Set[str],
) -> List[Dict[str, Any]]:
    selected: List[Dict[str, Any]] = []
    families = set(used_families)
    sources = set(used_sources)
    for profile_name, label, role in FALLBACK_PROFILES:
        candidates = _v51_family_candidates(models, role, families, sources)
        if not candidates:
            logging.warning("Não foi encontrado fallback para perfil %s.", profile_name)
            continue
        ranked = sorted(
            candidates,
            key=lambda model: _v51_fallback_score(model, role, selected, sources),
            reverse=True,
        )
        chosen = ranked[0]
        chosen["_fallback_profile"] = profile_name
        chosen["_fallback_label"] = label
        chosen["_fallback_score"] = _v51_fallback_score(chosen, role, selected, sources)
        selected.append(chosen)
        families.add(chosen["_family"])
        sources.add(chosen["_source"])
        if len(selected) >= FALLBACK_COUNT:
            break
    return selected


# =============================================================================
# SELEÇÃO V5.2 (padrão) — correção dos defeitos A1-A9 da auditoria
# =============================================================================
# Base = funções de seleção da infraestrutura (score com Artificial Analysis +
# penalidade de confiabilidade, contexto em tokens, fórmulas por papel nos
# fallbacks, -25 por provedor repetido), com:
#   * família canônica entre provedores (canonical_family) -> A9;
#   * ordem total determinística: rotas e candidatos ordenados por
#     (model_id, source) ANTES de qualquer max()/sorted() estável -> A1;
#   * bônus por provedor da V5.1 (_V51_SOURCE_BONUS) como preferência de rota.
# Rollback: HERMES_V5_SELECTION=5.1 restaura a seleção V5.1 original.

def _route_order(model: Dict[str, Any]) -> Tuple[str, str]:
    return (str(model.get("_model_id") or ""), str(model.get("_source") or ""))


def _v52_group_by_family(models: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for model in sorted(models, key=_route_order):
        groups.setdefault(canonical_family(model["_family"]), []).append(model)
    return dict(sorted(groups.items()))


def _v52_best_route_for_family(
    models: List[Dict[str, Any]],
    role: str,
    used_sources: Optional[Set[str]] = None,
) -> Optional[Dict[str, Any]]:
    used_sources = used_sources or set()

    def route_score(model: Dict[str, Any]) -> float:
        score = score_role(model, role)
        if model["_source"] not in used_sources:
            score += SOURCE_BONUS.get(model["_source"], 0)
        if model.get("_context", 0) >= MIN_CONTEXT:
            score += 3
        return score

    if not models:
        return None
    return max(sorted(models, key=_route_order), key=route_score)


def _v52_family_candidates(
    models: List[Dict[str, Any]],
    role: str,
    used_families: Set[str],
    used_sources: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    used = {canonical_family(f) for f in used_families}
    result = []
    for family, routes in _v52_group_by_family(models).items():
        if family in used:
            continue
        best = best_route_for_family(routes, role, used_sources=used_sources)
        if best:
            candidate = copy.deepcopy(best)
            candidate["_role_score"] = score_role(candidate, role)
            result.append(candidate)
    return sorted(result, key=_route_order)


def _v52_fallback_score(
    model: Dict[str, Any],
    profile: str,
    selected: List[Dict[str, Any]],
    used_sources: Set[str],
) -> float:
    """fallback_score da infraestrutura + a mesma penalidade (-25) quando o fallback
    é do provedor do MAIN/MOA (achado A13): cota esgotada nesse provedor derrubaria o
    primário E o fallback juntos. Ainda permite quando não há outra fonte."""
    base = _v4_fallback_score(model, profile, selected, used_sources)
    primary_sources = set(used_sources) - {p["_source"] for p in selected}
    if model["_source"] in primary_sources:
        base -= 25
    return base


_v4_group_by_family = group_by_family
_v4_best_route_for_family = best_route_for_family
_v4_family_candidates = family_candidates
_v4_score_role = score_role
_v4_choose_main = choose_main
_v4_choose_moa = choose_moa
_v4_choose_fallbacks = choose_fallbacks
_v4_fallback_score = fallback_score
_V4_SOURCE_BONUS = dict(SOURCE_BONUS)

SELECTION_MODE = os.environ.get("HERMES_V5_SELECTION", "5.2").strip()

if SELECTION_MODE == "5.1":
    # Seleção V5.1 original (idêntica à antiga "V5 integrated").
    score_role = _v51_score_role
    choose_main = _v51_choose_main
    choose_moa = _v51_choose_moa
    choose_fallbacks = _v51_choose_fallbacks
else:
    SELECTION_MODE = "5.2"
    SOURCE_BONUS = dict(_V51_SOURCE_BONUS)
    group_by_family = _v52_group_by_family
    best_route_for_family = _v52_best_route_for_family
    family_candidates = _v52_family_candidates
    fallback_score = _v52_fallback_score
    # score_role, choose_main, choose_moa, choose_moa_references, choose_fallbacks e
    # fallback_score: implementações da infraestrutura, que chamam as globais acima.

SELECTOR_VERSION = "5.2.5"


def main() -> int:
    # Windows: console cp1252 quebra com acentos/emojis do log.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(
        description=(
            "Seleciona automaticamente LLMs gratuitas de "
            "OpenRouter, Nous, Cloudflare, NVIDIA e Google para Hermes."
        )
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read-only: calcula e mostra a seleção (propostos, rejeitados, diff) "
             "sem gravar NENHUM arquivo nem reiniciar nada.",
    )

    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignora HERMES_MIN_IMPROVEMENT ao trocar MAIN/MOA.",
    )

    parser.add_argument(
        "--no-restart",
        action="store_true",
        help="Grava o config mas NÃO reinicia o gateway (warm-up ainda roda).",
    )

    parser.add_argument(
        "--skip-probe",
        action="store_true",
        help="Pula o probe. Só permitido com --dry-run (V5.2.2, fail-closed).",
    )

    parser.add_argument(
        "--cron-mode",
        action="store_true",
        help="Modo cron: warm-up antes do restart e restart --no-block "
             "(evita auto-suicídio quando roda dentro do gateway).",
    )

    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Mostra logs detalhados.",
    )

    args = parser.parse_args()

    print(f"Hermes Free LLM Selector V{SELECTOR_VERSION} "
          f"(arquivo único; seleção {SELECTION_MODE})")
    try:
        return run(args)
    except KeyboardInterrupt:
        print(
            "\nInterrompido.",
            file=sys.stderr,
        )
        return 130
    except SelectionAborted as exc:
        # R1 (V5.2.2): fail-closed — nada gravado, gateway intacto, causa explícita.
        logging.error("SELEÇÃO ABORTADA (exit %d): %s", EXIT_SELECTION_ABORTED, exc)
        if READ_ONLY:
            print_dry_run_report({}, None, aborted=str(exc))
        return EXIT_SELECTION_ABORTED
    except AuditBlocked as exc:
        logging.error("BLOQUEADO SEM AUDITORIA: %s. config.yaml NÃO foi alterado.", exc)
        return EXIT_AUDIT_BLOCKED
    except Exception as exc:
        logging.exception(
            "ERRO FATAL: %s",
            exc,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
