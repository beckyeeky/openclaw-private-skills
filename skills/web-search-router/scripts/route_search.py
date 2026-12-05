#!/usr/bin/env python3
"""Deterministic search & fetch router for DeepSeek, Exa, and Tavily.

Replaces multi-turn LLM env-var probing, manual doc lookup, and manual failover
with a single fast CLI call while reusing untouched upstream provider scripts.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
DEEPSEEK_SCRIPT = BASE_DIR / "scripts" / "deepseek" / "query.py"
EXA_SCRIPT = BASE_DIR / "scripts" / "exa" / "query.py"
TAVILY_SEARCH_SCRIPT = BASE_DIR / "scripts" / "tavily" / "search.py"
TAVILY_EXTENDED_SCRIPT = BASE_DIR / "scripts" / "tavily" / "extended.py"

VALID_PROVIDERS = ("deepseek", "exa", "tavily")
DEFAULT_TIMEOUT = 25.0
EXA_CACHE_TTL_SECONDS = 86400
DEEPSEEK_MAX_QUERY_CHARS = 128
DEEPSEEK_MIN_RERANK_SCORE = 1.5

BASE_SEARCH_ORDERS: dict[str, list[str]] = {
    "default": ["deepseek", "tavily", "exa"],
    "semantic": ["exa", "deepseek", "tavily"],
    "research": ["tavily", "exa", "deepseek"],
}
BASE_FETCH_ORDER: list[str] = ["deepseek", "tavily", "exa"]



_SECRET_RE = re.compile(
    r"(?i)((?:api[_-]?key|authorization|bearer|token|secret)['\"=: ]+)[^'\"\s,}]{6,}"
)


def redact_text(value: str) -> str:
    return _SECRET_RE.sub(r"\1[redacted]", value or "")


def redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_obj(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_obj(item) for key, item in value.items()}
    return value


def validate_public_url(url: str) -> str | None:
    parts = urlsplit((url or "").strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        return "invalid_url"
    return None


def _has_tavily_key() -> bool:
    if (os.environ.get("TAVILY_API_KEY") or "").strip():
        return True
    raw_list = os.environ.get("TAVILY_API_KEYS") or ""
    if any(item.strip() for item in raw_list.replace("\n", ",").split(",")):
        return True
    for k, v in os.environ.items():
        if k.startswith("TAVILY_API_KEY_") and (v or "").strip():
            return True
    return False


def has_credentials(provider: str) -> bool:
    if provider == "deepseek":
        return bool((os.environ.get("DEEPSEEK_API_KEY") or "").strip())
    if provider == "exa":
        return bool((os.environ.get("EXA_API_KEY") or "").strip())
    if provider == "tavily":
        return _has_tavily_key()
    return False


def get_override() -> tuple[str | None, str | None]:
    raw = os.environ.get("SEARCH_PROVIDER_OVERRIDE", "")
    val = raw.strip().lower()
    if not val:
        return None, None
    if val in VALID_PROVIDERS:
        return val, None
    return None, "invalid_SEARCH_PROVIDER_OVERRIDE_ignored"


def build_provider_order(
    command: str,
    mode: str,
    explicit_provider: str | None,
    no_fallback: bool,
) -> tuple[list[str], list[str]]:
    warnings: list[str] = []
    base = list(BASE_FETCH_ORDER if command == "fetch" else BASE_SEARCH_ORDERS[mode])

    if explicit_provider:
        if no_fallback:
            return [explicit_provider], warnings
        ordered = [explicit_provider] + [p for p in base if p != explicit_provider]
        return ordered, warnings

    override, warn = get_override()
    if warn:
        warnings.append(warn)
    if override:
        ordered = [override] + [p for p in base if p != override]
        return ordered, warnings

    return base, warnings


def _run_subprocess(cmd: list[str], timeout: float) -> tuple[int, str, str, bool]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr, False
    except subprocess.TimeoutExpired:
        return 124, "", "", True
    except OSError:
        return 127, "", "", False


def _classify_status_from_text(text: str) -> str:
    m = re.search(r"\b(400|401|402|403|404|408|429|5\d\d)\b", text)
    if not m:
        low = text.lower()
        if "timeout" in low or "timed out" in low:
            return "timeout"
        if "network" in low or "connection" in low or "urlopen" in low or "dns" in low:
            return "network_error"
        return "provider_error"
    code = int(m.group(1))
    if code == 400:
        return "bad_request"
    if code == 401:
        return "auth_error"
    if code == 402:
        return "quota_exceeded"
    if code == 403:
        return "permission_or_paywall"
    if code == 404:
        return "not_found"
    if code == 408:
        return "timeout"
    if code == 429:
        return "rate_limited"
    return "server_error"


def _parse_json_safe(text: str) -> Any | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def _exa_cache_path() -> Path:
    return Path(
        os.environ.get("EXA_TOOLS_CACHE_FILE", "/tmp/web_search_router_exa_tools.json")
    )


def _exa_cache_key() -> str:
    url = os.environ.get("EXA_MCP_URL", "https://mcp.exa.ai/mcp").strip()
    tools = os.environ.get("EXA_MCP_TOOLS", "").strip()
    return f"{url}|{tools}"


def _load_exa_tools(timeout: float, refresh: bool = False) -> tuple[list[dict[str, Any]] | None, str | None]:
    cache_path = _exa_cache_path()
    cache_key = _exa_cache_key()
    now = time.time()

    if not refresh and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("key") == cache_key
                and isinstance(cached.get("ts"), (int, float))
                and (now - float(cached["ts"])) < EXA_CACHE_TTL_SECONDS
                and isinstance(cached.get("tools"), list)
            ):
                return cached["tools"], None
        except Exception:
            pass

    rc, out, err, timed_out = _run_subprocess(
        [sys.executable, str(EXA_SCRIPT), "list_tools"],
        timeout=timeout,
    )
    if timed_out:
        return None, "timeout"
    payload = _parse_json_safe(out)
    if rc != 0 or not isinstance(payload, dict):
        return None, _classify_status_from_text(err or out)
    if "error" in payload:
        return None, _classify_status_from_text(json.dumps(payload["error"]))
    tools = payload.get("result", {}).get("tools")
    if not isinstance(tools, list):
        return None, "invalid_exa_tools_schema"

    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"key": cache_key, "ts": now, "tools": tools}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(cache_path)
    except OSError:
        pass
    return tools, None


def _pick_exa_search_tool(tools: list[dict[str, Any]]) -> dict[str, Any] | None:
    by_name = {t.get("name", ""): t for t in tools if isinstance(t, dict)}
    for preferred in ("web_search_exa", "web_search", "search"):
        if preferred in by_name:
            return by_name[preferred]
    for t in tools:
        name = str(t.get("name", "")).lower()
        if "search" in name and "similar" not in name:
            return t
    return None


def _pick_exa_fetch_tool(tools: list[dict[str, Any]]) -> dict[str, Any] | None:
    by_name = {t.get("name", ""): t for t in tools if isinstance(t, dict)}
    for preferred in ("web_fetch_exa", "crawling_exa", "get_contents_exa", "get_contents", "crawl"):
        if preferred in by_name:
            return by_name[preferred]
    for t in tools:
        name = str(t.get("name", "")).lower()
        if "fetch" in name or "crawl" in name or "content" in name:
            return t
    return None


def _call_deepseek_search(
    query: str, count: int, content: bool, timeout: float
) -> tuple[bool, Any, str | None]:
    if len(query) > DEEPSEEK_MAX_QUERY_CHARS:
        return False, None, "query_too_long_for_deepseek"
    cmd = [
        sys.executable,
        str(DEEPSEEK_SCRIPT),
        "search",
        query,
        "--count",
        str(max(1, min(count, 20))),
        "--retries",
        "0",
        "--timeout",
        str(timeout),
    ]
    if content:
        cmd.append("--content")
    rc, out, err, timed_out = _run_subprocess(cmd, timeout=timeout + 5.0)
    if timed_out:
        return False, None, "timeout"
    if rc != 0:
        err_json = _parse_json_safe(err)
        if isinstance(err_json, dict) and isinstance(err_json.get("error"), dict):
            eobj = err_json["error"]
            status = eobj.get("status")
            code = str(eobj.get("code") or "")
            if status in (401,):
                return False, None, "auth_error"
            if status in (402,):
                return False, None, "quota_exceeded"
            if status in (403,):
                return False, None, "permission_or_paywall"
            if status in (429,):
                return False, None, "rate_limited"
            if status in (400,):
                return False, None, "bad_request"
            if isinstance(status, int) and status >= 500:
                return False, None, "server_error"
            if "timeout" in code:
                return False, None, "timeout"
            if "network" in code:
                return False, None, "network_error"
            return False, None, code or "provider_error"
        return False, None, _classify_status_from_text(err)
    payload = _parse_json_safe(out)
    if payload is None:
        return False, None, "invalid_json"
    return True, payload, None


def _call_deepseek_fetch(url: str, timeout: float) -> tuple[bool, Any, str | None]:
    cmd = [
        sys.executable,
        str(DEEPSEEK_SCRIPT),
        "fetch",
        url,
        "--retries",
        "0",
        "--timeout",
        str(timeout),
    ]
    rc, out, err, timed_out = _run_subprocess(cmd, timeout=timeout + 5.0)
    if timed_out:
        return False, None, "timeout"
    if rc != 0:
        err_json = _parse_json_safe(err)
        if isinstance(err_json, dict) and isinstance(err_json.get("error"), dict):
            status = err_json["error"].get("status")
            if status == 403:
                return False, None, "permission_or_paywall"
            if status == 404:
                return False, None, "not_found"
            if status == 401:
                return False, None, "auth_error"
            if status == 402:
                return False, None, "quota_exceeded"
            if status == 429:
                return False, None, "rate_limited"
            return False, None, str(err_json["error"].get("code") or "provider_error")
        return False, None, _classify_status_from_text(err)
    payload = _parse_json_safe(out)
    if not isinstance(payload, dict):
        return False, None, "invalid_json"
    content_text = payload.get("content") or payload.get("markdown") or payload.get("text") or ""
    if isinstance(content_text, str) and not content_text.strip():
        return False, None, "empty_result"
    return True, payload, None


def _call_exa_search(query: str, count: int, timeout: float) -> tuple[bool, Any, str | None]:
    tools, err = _load_exa_tools(timeout=timeout)
    if err or not tools:
        return False, None, err or "exa_tools_unavailable"
    tool = _pick_exa_search_tool(tools)
    if not tool:
        return False, None, "exa_search_tool_not_found"
    props = (tool.get("inputSchema") or {}).get("properties") or {}
    params: dict[str, Any] = {}
    if "query" in props:
        params["query"] = query
    else:
        params["query"] = query
    for key in ("numResults", "num_results", "count", "maxResults"):
        if key in props:
            params[key] = max(1, min(count, 20))
            break

    rc, out, stderr_text, timed_out = _run_subprocess(
        [sys.executable, str(EXA_SCRIPT), "call_tool", tool["name"], json.dumps(params, ensure_ascii=False)],
        timeout=timeout + 5.0,
    )
    if timed_out:
        return False, None, "timeout"
    payload = _parse_json_safe(out)
    if rc != 0 or not isinstance(payload, dict):
        return False, None, _classify_status_from_text(stderr_text or out)
    if "error" in payload:
        return False, None, _classify_status_from_text(json.dumps(payload["error"]))
    result = payload.get("result")
    if isinstance(result, dict) and result.get("isError"):
        return False, None, _classify_status_from_text(json.dumps(result))
    return True, {"tool": tool["name"], "result": result}, None


def _call_exa_fetch(url: str, timeout: float) -> tuple[bool, Any, str | None]:
    tools, err = _load_exa_tools(timeout=timeout)
    if err or not tools:
        return False, None, err or "exa_tools_unavailable"
    tool = _pick_exa_fetch_tool(tools)
    if not tool:
        return False, None, "exa_fetch_tool_not_found"
    props = (tool.get("inputSchema") or {}).get("properties") or {}
    params: dict[str, Any] = {}
    if "url" in props:
        params["url"] = url
    elif "urls" in props:
        params["urls"] = [url]
    else:
        return False, None, "exa_fetch_schema_unsupported"

    rc, out, stderr_text, timed_out = _run_subprocess(
        [sys.executable, str(EXA_SCRIPT), "call_tool", tool["name"], json.dumps(params, ensure_ascii=False)],
        timeout=timeout + 5.0,
    )
    if timed_out:
        return False, None, "timeout"
    payload = _parse_json_safe(out)
    if rc != 0 or not isinstance(payload, dict):
        return False, None, _classify_status_from_text(stderr_text or out)
    if "error" in payload:
        return False, None, _classify_status_from_text(json.dumps(payload["error"]))
    result = payload.get("result")
    if isinstance(result, dict) and result.get("isError"):
        return False, None, _classify_status_from_text(json.dumps(result))
    return True, {"tool": tool["name"], "result": result}, None


def _call_tavily_search(
    query: str, count: int, mode: str, timeout: float
) -> tuple[bool, Any, str | None]:
    capped = max(1, min(count, 20))
    if mode == "research":
        cmd = [
            sys.executable,
            str(TAVILY_EXTENDED_SCRIPT),
            "search",
            query,
            "--max",
            str(capped),
        ]
    else:
        cmd = [
            sys.executable,
            str(TAVILY_SEARCH_SCRIPT),
            query,
            "--max",
            str(capped),
            "--format",
            "json",
        ]
    rc, out, err, timed_out = _run_subprocess(cmd, timeout=max(timeout, 45.0) + 5.0)
    if timed_out:
        return False, None, "timeout"
    payload = _parse_json_safe(out)
    if rc != 0:
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            return False, None, str(payload["error"].get("type") or "provider_error")
        return False, None, _classify_status_from_text(err or out)
    if payload is None:
        return False, None, "invalid_json"
    return True, payload, None


def _call_tavily_fetch(url: str, timeout: float) -> tuple[bool, Any, str | None]:
    cmd = [sys.executable, str(TAVILY_EXTENDED_SCRIPT), "extract", url]
    rc, out, err, timed_out = _run_subprocess(cmd, timeout=max(timeout, 45.0) + 5.0)
    if timed_out:
        return False, None, "timeout"
    payload = _parse_json_safe(out)
    if rc != 0:
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            return False, None, str(payload["error"].get("type") or "provider_error")
        return False, None, _classify_status_from_text(err or out)
    if payload is None:
        return False, None, "invalid_json"
    return True, payload, None


def _needs_deepseek_supplement(payload: Any) -> tuple[bool, str | None]:
    if not isinstance(payload, dict):
        return False, None
    results = payload.get("results")
    if not isinstance(results, list) or len(results) == 0:
        return True, "deepseek_empty_results"
    scores: list[float] = []
    for item in results:
        if isinstance(item, dict):
            val = item.get("rerank_score")
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                scores.append(float(val))
    if scores and max(scores) < DEEPSEEK_MIN_RERANK_SCORE:
        return True, f"deepseek_max_rerank_score_below_{DEEPSEEK_MIN_RERANK_SCORE}"
    return False, None


def execute_search(args: argparse.Namespace) -> dict[str, Any]:
    order, warnings = build_provider_order("search", args.mode, args.provider, args.no_fallback)
    attempts: list[dict[str, Any]] = []

    available = [p for p in order if has_credentials(p)]
    if not available:
        return {
            "ok": False,
            "command": "search",
            "mode": args.mode,
            "error": "no_configured_providers",
            "hint": "Set at least one of DEEPSEEK_API_KEY, EXA_API_KEY, or TAVILY_API_KEY / TAVILY_API_KEYS.",
            "warnings": warnings,
            "attempts": [{"provider": p, "status": "skipped", "reason": "missing_key"} for p in order],
        }

    tried: set[str] = set()
    primary_provider: str | None = None
    primary_data: Any = None

    for provider in order:
        if not has_credentials(provider):
            attempts.append({"provider": provider, "status": "skipped", "reason": "missing_key"})
            continue
        tried.add(provider)
        if provider == "deepseek":
            ok, data, err = _call_deepseek_search(args.query, args.count, args.content, args.timeout)
        elif provider == "exa":
            ok, data, err = _call_exa_search(args.query, args.count, args.timeout)
        else:
            ok, data, err = _call_tavily_search(args.query, args.count, args.mode, args.timeout)

        if ok:
            attempts.append({"provider": provider, "status": "ok"})
            primary_provider = provider
            primary_data = data
            break
        attempts.append({"provider": provider, "status": "failed", "reason": err})
        if err == "bad_request" and args.no_fallback:
            break

    if primary_provider is None:
        return {
            "ok": False,
            "command": "search",
            "mode": args.mode,
            "error": "all_providers_failed",
            "warnings": warnings,
            "attempts": attempts,
        }

    result: dict[str, Any] = {
        "ok": True,
        "command": "search",
        "mode": args.mode,
        "provider": primary_provider,
        "warnings": warnings,
        "attempts": attempts,
        "data": primary_data,
    }

    # DeepSeek empty or low rerank_score (< 1.5) auto-supplement
    if primary_provider == "deepseek" and not args.no_fallback:
        should_supp, supp_reason = _needs_deepseek_supplement(primary_data)
        if should_supp:
            for supp_provider in order:
                if supp_provider in tried or not has_credentials(supp_provider):
                    continue
                tried.add(supp_provider)
                if supp_provider == "exa":
                    ok, data, err = _call_exa_search(args.query, args.count, args.timeout)
                elif supp_provider == "tavily":
                    ok, data, err = _call_tavily_search(args.query, args.count, args.mode, args.timeout)
                else:
                    continue
                if ok:
                    attempts.append(
                        {"provider": supp_provider, "status": "ok", "role": "supplement", "trigger": supp_reason}
                    )
                    result["supplement"] = {
                        "provider": supp_provider,
                        "trigger": supp_reason,
                        "data": data,
                    }
                    break
                attempts.append(
                    {"provider": supp_provider, "status": "failed", "role": "supplement", "reason": err}
                )

    return result


def execute_fetch(args: argparse.Namespace) -> dict[str, Any]:
    invalid = validate_public_url(args.url)
    if invalid:
        return {"ok": False, "command": "fetch", "error": invalid, "attempts": []}
    order, warnings = build_provider_order("fetch", "default", args.provider, args.no_fallback)
    attempts: list[dict[str, Any]] = []

    if not any(has_credentials(p) for p in order):
        return {
            "ok": False,
            "command": "fetch",
            "error": "no_configured_providers",
            "warnings": warnings,
            "attempts": [{"provider": p, "status": "skipped", "reason": "missing_key"} for p in order],
        }

    for provider in order:
        if not has_credentials(provider):
            attempts.append({"provider": provider, "status": "skipped", "reason": "missing_key"})
            continue
        if provider == "deepseek":
            ok, data, err = _call_deepseek_fetch(args.url, args.timeout)
        elif provider == "tavily":
            ok, data, err = _call_tavily_fetch(args.url, args.timeout)
        else:
            ok, data, err = _call_exa_fetch(args.url, args.timeout)

        if ok:
            attempts.append({"provider": provider, "status": "ok"})
            return {
                "ok": True,
                "command": "fetch",
                "provider": provider,
                "warnings": warnings,
                "attempts": attempts,
                "data": data,
            }
        attempts.append({"provider": provider, "status": "failed", "reason": err})
        if err == "permission_or_paywall":
            return {
                "ok": False,
                "command": "fetch",
                "error": "permission_or_paywall",
                "warnings": warnings,
                "attempts": attempts,
            }

    return {
        "ok": False,
        "command": "fetch",
        "error": "all_providers_failed",
        "warnings": warnings,
        "attempts": attempts,
    }


def execute_research(args: argparse.Namespace) -> dict[str, Any]:
    if not has_credentials("tavily"):
        return {
            "ok": False,
            "command": "research",
            "error": "missing_key",
            "provider": "tavily",
        }
    rc, out, err, timed_out = _run_subprocess(
        [sys.executable, str(TAVILY_EXTENDED_SCRIPT), "research", args.query],
        timeout=50.0,
    )
    if timed_out:
        return {"ok": False, "command": "research", "provider": "tavily", "error": "research_submission_uncertain"}
    payload = _parse_json_safe(out)
    if rc != 0 or payload is None:
        err_type = (
            payload.get("error", {}).get("type")
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict)
            else _classify_status_from_text(err or out)
        )
        return {"ok": False, "command": "research", "provider": "tavily", "error": err_type}
    return {"ok": True, "command": "research", "provider": "tavily", "data": payload}


def execute_status(args: argparse.Namespace) -> dict[str, Any]:
    if not has_credentials("tavily"):
        return {"ok": False, "command": "status", "error": "missing_key", "provider": "tavily"}
    rc, out, err, timed_out = _run_subprocess(
        [sys.executable, str(TAVILY_EXTENDED_SCRIPT), "status", args.request_id],
        timeout=30.0,
    )
    if timed_out:
        return {"ok": False, "command": "status", "provider": "tavily", "error": "timeout"}
    payload = _parse_json_safe(out)
    if rc != 0 or payload is None:
        err_type = (
            payload.get("error", {}).get("type")
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict)
            else _classify_status_from_text(err or out)
        )
        return {"ok": False, "command": "status", "provider": "tavily", "error": err_type}
    return {"ok": True, "command": "status", "provider": "tavily", "data": payload}


def execute_status_env() -> dict[str, Any]:
    override, warn = get_override()
    return {
        "ok": True,
        "command": "status-env",
        "override": override or "unset",
        "warning": warn,
        "configured": {p: has_credentials(p) for p in VALID_PROVIDERS},
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="route_search.py",
        description="Deterministic search/fetch router for DeepSeek, Exa, and Tavily.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("search", help="Run a routed web search")
    s.add_argument("query", help="Search query")
    s.add_argument(
        "--mode",
        choices=("default", "semantic", "research"),
        default="default",
        help="default=news/general (DeepSeek first), semantic=papers/repos/entities (Exa first), research=multi-source synthesis (Tavily advanced first)",
    )
    s.add_argument("--count", type=int, default=5, help="Max results (1-20)")
    s.add_argument("--content", action="store_true", help="Request page content when using DeepSeek")
    s.add_argument("--provider", choices=VALID_PROVIDERS, default=None, help="Pin preferred provider for this call")
    s.add_argument("--no-fallback", action="store_true", help="Do not failover or supplement across providers")
    s.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Per-provider timeout in seconds")

    f = sub.add_parser("fetch", help="Fetch single URL content via search providers")
    f.add_argument("url", help="Target http(s) URL")
    f.add_argument("--provider", choices=VALID_PROVIDERS, default=None, help="Pin preferred provider")
    f.add_argument("--no-fallback", action="store_true", help="Do not failover across providers")
    f.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Per-provider timeout in seconds")

    r = sub.add_parser("research", help="Submit async Tavily Research task (no fallback)")
    r.add_argument("query", help="Research question")

    st = sub.add_parser("status", help="Check Tavily Research request status")
    st.add_argument("request_id", help="Request ID from research command")

    sub.add_parser("status-env", help="Show configured providers and override without printing keys")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "search":
        res = execute_search(args)
    elif args.command == "fetch":
        res = execute_fetch(args)
    elif args.command == "research":
        res = execute_research(args)
    elif args.command == "status":
        res = execute_status(args)
    else:
        res = execute_status_env()

    print(json.dumps(redact_obj(res), ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
