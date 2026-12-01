import base64
import concurrent.futures
import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HOME = pathlib.Path.home()
DATA_DIR = pathlib.Path(os.environ.get("AI_QUOTA_WIDGET_HOME") or HOME / ".ai-quota-widget").expanduser().resolve()
CODEX_PROFILES_DIR = DATA_DIR / "codex-profiles"
CONFIG_FILE = DATA_DIR / "config.json"
CACHE_FILE = DATA_DIR / "cache.json"

CODEX_ACTIVE_AUTH = pathlib.Path(os.environ.get("CODEX_HOME") or HOME / ".codex").expanduser() / "auth.json"
T3_USERDATA = HOME / ".t3" / "userdata"
T3_SETTINGS = T3_USERDATA / "settings.json"
T3_ANTIGRAVITY_ROOT = T3_USERDATA / "providers" / "antigravity"
T3_CODEX_ROOT = T3_USERDATA / "providers" / "codex"
CLAUDE_CREDS = HOME / ".claude" / ".credentials.json"
OPENCODE_DB = HOME / ".local" / "share" / "opencode" / "opencode.db"

OPENAI_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
OPENAI_TOKEN_URL = "https://auth.openai.com/oauth/token"
OPENAI_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
OPENCODE_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
AG_SANDBOX_HOST = "https://daily-cloudcode-pa.sandbox.googleapis.com"
AG_DAILY_HOST = "https://daily-cloudcode-pa.googleapis.com"
AG_PROD_HOST = "https://cloudcode-pa.googleapis.com"
AG_USER_AGENT = "antigravity/hub/2.10.0"
AG_USER_AGENT_FALLBACK = "antigravity/99.0.0"

# Minimum seconds between live Anthropic OAuth usage calls to avoid HTTP 429
CLAUDE_MIN_POLL_SEC = 180
CLAUDE_FORCE_MIN_SEC = 35
BUILTIN_PROVIDERS = ("codex", "antigravity", "claude", "opencode")

_lock = threading.RLock()
# Serializes whole refresh cycles: concurrent cycles would spend the same single-use Codex refresh
# token twice and overwrite each other's cache (losing the Claude poll timestamp).
_collect_lock = threading.RLock()


def ensure_dirs():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CODEX_PROFILES_DIR.mkdir(parents=True, exist_ok=True)


def load_json(path: pathlib.Path, default):
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        pass
    return default


def save_json(path: pathlib.Path, data):
    with _lock:
        ensure_dirs()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            raise


def _cache_set_account(cache: dict, uid: str, rec: dict):
    with _lock:
        cache.setdefault("accounts", {})[uid] = rec


def _is_window_expired(window: dict | None) -> bool:
    if not isinstance(window, dict):
        return False
    reset_at = window.get("reset_at")
    if not isinstance(reset_at, str) or not reset_at:
        return False
    try:
        dt = datetime.fromisoformat(reset_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return False
        return dt <= datetime.now(timezone.utc)
    except ValueError:
        return False


def _reset_is_weekly(reset_at: str | None) -> bool:
    """Return True when a bucket's reset timestamp is more than 24h ahead (weekly, not 5h)."""
    if not isinstance(reset_at, str) or not reset_at:
        return False
    try:
        dt = datetime.fromisoformat(reset_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return False
        return (dt - datetime.now(timezone.utc)).total_seconds() > 86400
    except ValueError:
        return False


def default_config():
    return {
        "always_on_top": True,
        "compact": False,
        "only_free": False,
        "notify_on_reset": True,
        "theme": "dark",
        "corner": "bottom-right",
        "pos": None,
        "aliases": {},
        "enabled_providers": [],
        "custom_providers": {},
    }


def load_config():
    with _lock:
        cfg = default_config()
        saved = load_json(CONFIG_FILE, None)
        if isinstance(saved, dict):
            if "enabled_providers" not in saved:
                cfg["enabled_providers"] = list(BUILTIN_PROVIDERS)
            cfg.update(saved)
        if not isinstance(cfg["aliases"], dict):
            cfg["aliases"] = {}
        if not isinstance(cfg["enabled_providers"], list):
            cfg["enabled_providers"] = []
        if not isinstance(cfg["custom_providers"], dict):
            cfg["custom_providers"] = {}
        return cfg


def save_config(cfg):
    with _lock:
        save_json(CONFIG_FILE, cfg)


def load_cache():
    with _lock:
        return load_json(CACHE_FILE, {"accounts": {}, "meta": {}})


def save_cache(cache):
    with _lock:
        save_json(CACHE_FILE, cache)


def _decode_jwt_payload(token: str) -> dict:
    if not token or "." not in token:
        return {}
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part).decode("utf-8", errors="ignore"))
    except Exception:
        return {}


def _epoch_to_iso(ts) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except Exception:
        return None


def _short_email(email: str) -> str:
    if not email:
        return ""
    return email.split("@")[0]


def _http_json(url: str, headers: dict, method: str = "GET", payload: dict | None = None, timeout: int = 12):
    data = None
    req_headers = dict(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. CHATGPT / CODEX (MULTI-ACCOUNT)
# ---------------------------------------------------------------------------

def _extract_codex_meta(auth_data: dict) -> dict:
    toks = auth_data.get("tokens") or {}
    id_claims = _decode_jwt_payload(toks.get("id_token", ""))
    acc_claims = _decode_jwt_payload(toks.get("access_token", ""))
    auth_claim = acc_claims.get("https://api.openai.com/auth") or id_claims.get("https://api.openai.com/auth") or {}
    profile_claim = acc_claims.get("https://api.openai.com/profile") or id_claims.get("https://api.openai.com/profile") or {}
    email = (id_claims.get("email") or profile_claim.get("email") or "").strip()
    account_id = (toks.get("account_id") or auth_claim.get("chatgpt_account_id") or "").strip()
    user_id = (auth_claim.get("chatgpt_user_id") or id_claims.get("sub") or "").strip()
    plan = (auth_claim.get("chatgpt_plan_type") or "").strip()
    exp = acc_claims.get("exp")

    # Unique key per seat: in ChatGPT Business/Team, all seats share the same workspace account_id,
    # so we combine account_id with user_id (or email) to avoid overwriting other accounts.
    user_key = user_id or email.lower()
    if account_id and user_key:
        profile_key = f"{account_id}__{user_key}"
    else:
        profile_key = user_key or account_id

    return {
        "email": email,
        "account_id": account_id,
        "user_id": user_id,
        "profile_key": profile_key,
        "plan": plan,
        "exp": exp,
        "access_token": toks.get("access_token", ""),
        "refresh_token": toks.get("refresh_token", ""),
    }


def _safe_filename(key: str) -> str:
    return "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in key)[:110]


def sync_active_codex_profile() -> str | None:
    """Capture ~/.codex/auth.json into codex-profiles automatically whenever active account changes."""
    ensure_dirs()
    if not CODEX_ACTIVE_AUTH.exists():
        return None
    try:
        data = json.loads(CODEX_ACTIVE_AUTH.read_text(encoding="utf-8"))
        meta = _extract_codex_meta(data)
        profile_key = meta["profile_key"]
        if not profile_key:
            return None
        profile_path = CODEX_PROFILES_DIR / f"{_safe_filename(profile_key)}.json"
        should_write = True
        if profile_path.exists():
            try:
                old = json.loads(profile_path.read_text(encoding="utf-8"))
                old_exp = _extract_codex_meta(old).get("exp") or 0
                new_exp = meta.get("exp") or 0
                if old_exp > new_exp and old.get("tokens", {}).get("access_token"):
                    should_write = False
            except Exception:
                pass
        if should_write:
            save_json(profile_path, data)
        return profile_key
    except Exception:
        return None


def _clean_t3_codex_label(display_name: str) -> str:
    name = (display_name or "").strip()
    for prefix in ("Codex - ", "ChatGPT - ", "Codex: ", "ChatGPT: "):
        if name.lower().startswith(prefix.lower()):
            name = name[len(prefix) :].strip()
            break
    return name


def _t3_codex_instances() -> list[dict]:
    """Read enabled Codex instances (including manual Shadow Homes) from T3 Code settings.json."""
    settings = load_json(T3_SETTINGS, None)
    if not isinstance(settings, dict):
        return []
    raw_instances = settings.get("providerInstances")
    if isinstance(raw_instances, dict):
        items = list(raw_instances.values())
    elif isinstance(raw_instances, list):
        items = raw_instances
    else:
        return []

    out: list[dict] = []
    for inst in items:
        if not isinstance(inst, dict) or not inst.get("enabled"):
            continue
        driver = str(inst.get("driver") or inst.get("driverKind") or "").lower()
        if driver != "codex":
            continue
        cfg_inst = inst.get("config") or {}
        if not isinstance(cfg_inst, dict):
            cfg_inst = {}
        shadow_raw = str(cfg_inst.get("shadowHomePath") or "").strip()
        home_raw = str(cfg_inst.get("homePath") or "").strip()
        base_raw = shadow_raw or home_raw
        if not base_raw:
            continue
        auth_path = pathlib.Path(base_raw).expanduser() / "auth.json"
        out.append(
            {
                "auth_path": auth_path,
                "display_name": _clean_t3_codex_label(str(inst.get("displayName") or "")),
                "has_own_instance": bool(shadow_raw),
            }
        )
    return out


def _codex_shadow_home_auth_files() -> list[pathlib.Path]:
    """All local ~/.codex* shadow homes plus any enabled Codex instance paths in T3 Code."""
    seen: set[str] = set()
    paths: list[pathlib.Path] = []

    def _add(p: pathlib.Path):
        try:
            key = str(p.resolve()).lower()
        except Exception:
            key = str(p).lower()
        if key not in seen:
            seen.add(key)
            paths.append(p)

    for inst in _t3_codex_instances():
        _add(inst["auth_path"])

    try:
        for d in sorted(HOME.glob(".codex*")):
            if d.is_dir():
                cand = d / "auth.json"
                if cand.exists():
                    _add(cand)
    except Exception:
        pass

    return paths


def _codex_auth_files() -> list[pathlib.Path]:
    seen: set[str] = set()
    files: list[pathlib.Path] = []

    def _add(p: pathlib.Path):
        try:
            key = str(p.resolve()).lower()
        except Exception:
            key = str(p).lower()
        if key not in seen:
            seen.add(key)
            files.append(p)

    _add(CODEX_ACTIVE_AUTH)
    for p in _codex_shadow_home_auth_files():
        _add(p)
    for p in CODEX_PROFILES_DIR.glob("*.json"):
        _add(p)
    if T3_CODEX_ROOT.exists():
        for p in T3_CODEX_ROOT.glob("*/shadow/auth.json"):
            _add(p)
    return files


def _propagate_codex_tokens(old_refresh_token: str, new_tokens: dict, last_refresh: str, skip: pathlib.Path):
    """OpenAI refresh tokens are single-use. After rotating one, every other auth file that still holds
    the old refresh token (Codex CLI's auth.json, T3 shadow copies, our profiles) must receive the new
    tokens, otherwise the owner of that file is logged out on its next refresh."""
    try:
        skip_resolved = skip.resolve()
    except Exception:
        skip_resolved = skip
    for p in _codex_auth_files():
        try:
            if not p.exists() or p.resolve() == skip_resolved:
                continue
            d = load_json(p, None)
            if not isinstance(d, dict):
                continue
            toks = d.get("tokens") or {}
            if toks.get("refresh_token") != old_refresh_token:
                continue
            updated = dict(d)
            updated["tokens"] = {**toks, **new_tokens}
            updated["last_refresh"] = last_refresh
            save_json(p, updated)
        except Exception:
            continue


def _refresh_codex_token(profile_path: pathlib.Path, auth_data: dict) -> dict | None:
    refresh_token = (auth_data.get("tokens") or {}).get("refresh_token")
    if not refresh_token:
        return None
    # Another process (Codex CLI, T3) may have rotated this token after we read it: reuse its result
    # instead of spending the old refresh token, which would be rejected as reused.
    on_disk = load_json(profile_path, None)
    if isinstance(on_disk, dict):
        disk_rt = (on_disk.get("tokens") or {}).get("refresh_token")
        disk_exp = _extract_codex_meta(on_disk).get("exp") or 0
        if disk_rt and disk_rt != refresh_token and disk_exp > (_extract_codex_meta(auth_data).get("exp") or 0):
            return on_disk
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": OPENAI_CLIENT_ID,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        OPENAI_TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "codex-cli"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        toks = dict(auth_data.get("tokens") or {})
        if res.get("access_token"):
            toks["access_token"] = res["access_token"]
        if res.get("refresh_token"):
            toks["refresh_token"] = res["refresh_token"]
        if res.get("id_token"):
            toks["id_token"] = res["id_token"]
        updated = dict(auth_data)
        updated["tokens"] = toks
        updated["last_refresh"] = datetime.now(timezone.utc).isoformat()
        save_json(profile_path, updated)
        rotated = {k: toks[k] for k in ("access_token", "refresh_token", "id_token") if toks.get(k)}
        _propagate_codex_tokens(refresh_token, rotated, updated["last_refresh"], profile_path)
        return updated
    except Exception:
        return None


def _discover_codex_profiles_detailed() -> tuple[dict[str, tuple[pathlib.Path, dict]], str | None, dict[str, dict]]:
    active_key = sync_active_codex_profile()
    profiles: dict[str, tuple[pathlib.Path, dict]] = {}
    instance_meta: dict[str, dict] = {}

    def _register(p: pathlib.Path, d: dict, prefer_live: bool = False):
        meta = _extract_codex_meta(d)
        pkey = meta["profile_key"]
        if not pkey:
            return None
        new_exp = meta.get("exp") or 0
        if pkey not in profiles:
            profiles[pkey] = (p, d)
        else:
            old_p, old_d = profiles[pkey]
            old_exp = _extract_codex_meta(old_d).get("exp") or 0
            old_is_managed_copy = old_p.parent.resolve() == CODEX_PROFILES_DIR.resolve()
            if new_exp > old_exp or (new_exp == old_exp and prefer_live and old_is_managed_copy):
                profiles[pkey] = (p, d)
        return pkey

    # 1. Read enabled T3 Code Codex instances (including manual Shadow Homes) first
    for inst in _t3_codex_instances():
        p = inst["auth_path"]
        if not p.exists():
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            pkey = _register(p, d, prefer_live=True)
            if pkey:
                prev = instance_meta.get(pkey) or {}
                instance_meta[pkey] = {
                    "display_name": inst["display_name"] or prev.get("display_name", ""),
                    "has_own_instance": bool(inst["has_own_instance"] or prev.get("has_own_instance")),
                }
        except Exception:
            continue

    # 2. Discover any local ~/.codex*/auth.json shadow homes (even outside T3 settings)
    for p in _codex_shadow_home_auth_files():
        if not p.exists():
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            pkey = _register(p, d, prefer_live=True)
            if pkey and p.resolve() != CODEX_ACTIVE_AUTH.resolve():
                prev = instance_meta.get(pkey) or {}
                instance_meta[pkey] = {
                    "display_name": prev.get("display_name", ""),
                    "has_own_instance": True,
                }
        except Exception:
            continue

    # 3. Read managed profiles (and migrate any legacy account_id-only filenames)
    for p in list(CODEX_PROFILES_DIR.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            meta = _extract_codex_meta(d)
            pkey = meta["profile_key"]
            if not pkey:
                continue
            expected = CODEX_PROFILES_DIR / f"{_safe_filename(pkey)}.json"
            if p.resolve() != expected.resolve():
                if not expected.exists():
                    save_json(expected, d)
                else:
                    old_exp = _extract_codex_meta(load_json(expected, {})).get("exp") or 0
                    if (meta.get("exp") or 0) > old_exp:
                        save_json(expected, d)
                try:
                    p.unlink()
                except Exception:
                    pass
                p = expected
            _register(p, d, prefer_live=False)
        except Exception:
            continue

    # 4. Also capture any legacy T3 Code managed shadow auth files
    if T3_CODEX_ROOT.exists():
        for p in T3_CODEX_ROOT.glob("*/shadow/auth.json"):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                _register(p, d, prefer_live=False)
            except Exception:
                continue

    return profiles, active_key, instance_meta


def _discover_codex_profiles() -> tuple[dict[str, tuple[pathlib.Path, dict]], str | None]:
    profiles, active_key, _ = _discover_codex_profiles_detailed()
    return profiles, active_key


def _fetch_one_codex(
    profile_key: str,
    path: pathlib.Path,
    auth_data: dict,
    is_active: bool,
    cfg: dict,
    cache: dict,
    t3_label: str = "",
    has_own_instance: bool = False,
) -> dict:
    uid = f"codex:{profile_key}"
    meta = _extract_codex_meta(auth_data)
    now = time.time()

    if meta.get("exp") and meta["exp"] - now < 120:
        refreshed = _refresh_codex_token(path, auth_data)
        if refreshed:
            auth_data = refreshed
            meta = _extract_codex_meta(auth_data)

    def query(m: dict):
        hdrs = {"Authorization": f"Bearer {m['access_token']}", "User-Agent": "codex-cli"}
        if m.get("account_id"):
            hdrs["ChatGPT-Account-Id"] = m["account_id"]
        return _http_json(OPENAI_USAGE_URL, hdrs, timeout=12)

    data = None
    err_note = None
    try:
        _, data = query(meta)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            refreshed = _refresh_codex_token(path, auth_data)
            if refreshed:
                auth_data = refreshed
                meta = _extract_codex_meta(auth_data)
                try:
                    _, data = query(meta)
                except Exception as e2:
                    err_note = f"Sessão expirada ({e2})"
            else:
                err_note = "Sessão expirada (reconecte)"
        else:
            err_note = f"HTTP {e.code}"
    except Exception:
        err_note = "Sem conexão"

    email = (data or {}).get("email") or meta.get("email") or ""
    plan = ((data or {}).get("plan_type") or meta.get("plan") or "").capitalize()
    default_label = t3_label or _short_email(email) or profile_key[:10]
    label = cfg.get("aliases", {}).get(uid) or default_label
    subtitle = f"{plan} · {_short_email(email)}" if plan and email else (plan or email)

    if data:
        rl = data.get("rate_limit") or {}
        pw = rl.get("primary_window")
        sw = rl.get("secondary_window")
        win5 = None
        if isinstance(pw, dict):
            win5 = {
                "used_percent": pw.get("used_percent"),
                "reset_at": _epoch_to_iso(pw.get("reset_at")),
                "tooltip": f"Janela 5h: {pw.get('used_percent')}% usado",
            }
        winw = None
        if isinstance(sw, dict):
            winw = {
                "used_percent": sw.get("used_percent"),
                "reset_at": _epoch_to_iso(sw.get("reset_at")),
                "tooltip": f"Semanal: {sw.get('used_percent')}% usado",
            }
        rec = {
            "id": uid,
            "raw_id": profile_key,
            "provider": "codex",
            "label": label,
            "email": email,
            "subtitle": subtitle,
            "is_active": is_active,
            "has_own_instance": bool(has_own_instance),
            "stale": False,
            "status_note": "",
            "window_5h": win5,
            "window_weekly": winw,
        }
        _cache_set_account(cache, uid, rec)
        return rec

    cached = (cache.get("accounts") or {}).get(uid)
    if cached:
        out = dict(cached)
        out["label"] = label
        out["is_active"] = is_active
        out["has_own_instance"] = bool(has_own_instance)
        out["stale"] = True
        out["status_note"] = err_note or "Offline"
        return out

    return {
        "id": uid,
        "raw_id": profile_key,
        "provider": "codex",
        "label": label,
        "email": email,
        "subtitle": subtitle,
        "is_active": is_active,
        "has_own_instance": bool(has_own_instance),
        "stale": True,
        "status_note": err_note or "Sem dados",
        "window_5h": None,
        "window_weekly": None,
    }


def find_codex_exe() -> str | None:
    for name in ("codex", "codex.cmd", "codex.exe"):
        in_path = shutil.which(name)
        if in_path:
            return in_path
    base = HOME / "AppData" / "Roaming" / "OpenBot" / "provider-runtimes" / "codex"
    if base.exists():
        matches = sorted(base.rglob("codex.exe"), reverse=True)
        if matches:
            return str(matches[0])
    return None


_login_lock = threading.Lock()
_active_login: dict | None = None


def copy_to_clipboard(text: str) -> bool:
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["clip.exe"],
            input=text,
            text=True,
            check=True,
            timeout=3,
            creationflags=creationflags,
        )
        return True
    except Exception:
        return False


def open_external_url(url: str) -> dict:
    if not isinstance(url, str) or not url.startswith("https://"):
        return {"ok": False, "error": "URL inválida"}
    try:
        os.startfile(url)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def cancel_codex_login() -> dict:
    global _active_login
    with _login_lock:
        sess = _active_login
        _active_login = None
    if sess:
        sess["cancelled"] = True
        proc = sess.get("proc")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        tmp_dir = sess.get("tmp_dir")
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    return {"ok": True}


def start_codex_login(on_complete=None) -> dict:
    """Start an isolated codex login server, return the OAuth URL immediately and watch completion."""
    global _active_login
    cancel_codex_login()

    codex_exe = find_codex_exe()
    if not codex_exe:
        return {"ok": False, "error": "Executável codex.exe não encontrado"}

    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="codex-login-"))
    env = dict(os.environ)
    env["CODEX_HOME"] = str(tmp_dir)
    # Prevent codex from silently opening the wrong default browser profile;
    # the user pastes the copied URL into whichever browser profile they want (or clicks "Abrir").
    env["BROWSER"] = "none"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.Popen(
            [codex_exe, "login", "-c", 'cli_auth_credentials_store="file"'],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            creationflags=creationflags,
        )
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return {"ok": False, "error": str(e)[:120]}

    sess = {
        "proc": proc,
        "tmp_dir": tmp_dir,
        "cancelled": False,
        "url": None,
        "lines": [],
    }
    url_ready = threading.Event()

    def _reader():
        try:
            if proc.stdout:
                for line in iter(proc.stdout.readline, ""):
                    sess["lines"].append(line.strip())
                    if not sess["url"]:
                        m = re.search(r"https://auth\.openai\.com/\S+", line)
                        if m:
                            sess["url"] = m.group(0)
                            url_ready.set()
        except Exception:
            pass
        finally:
            url_ready.set()

    threading.Thread(target=_reader, daemon=True).start()
    url_ready.wait(timeout=8.0)

    url = sess.get("url")
    if not url:
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)
        err_lines = [ln for ln in sess["lines"] if ln]
        return {"ok": False, "error": (err_lines[-1][:120] if err_lines else "Não foi possível iniciar o servidor de login")}

    with _login_lock:
        _active_login = sess

    copied = copy_to_clipboard(url)

    def _watcher():
        global _active_login
        result = None
        try:
            proc.wait(timeout=300)
            if sess["cancelled"]:
                return
            auth_file = tmp_dir / "auth.json"
            if not auth_file.exists():
                err_lines = [ln for ln in sess["lines"] if ln]
                result = {"ok": False, "error": err_lines[-1][:120] if err_lines else "Login não concluído"}
            else:
                data = json.loads(auth_file.read_text(encoding="utf-8"))
                meta = _extract_codex_meta(data)
                profile_key = meta["profile_key"]
                if not profile_key:
                    result = {"ok": False, "error": "Token sem identificação de conta"}
                else:
                    ensure_dirs()
                    target = CODEX_PROFILES_DIR / f"{_safe_filename(profile_key)}.json"
                    already_existed = target.exists()
                    save_json(target, data)
                    label = _short_email(meta.get("email", "")) or profile_key[:10]
                    result = {
                        "ok": True,
                        "account_id": profile_key,
                        "label": label,
                        "already_existed": already_existed,
                    }
        except subprocess.TimeoutExpired:
            if not sess["cancelled"]:
                try:
                    proc.terminate()
                except Exception:
                    pass
                result = {"ok": False, "error": "Tempo esgotado (5 min). Clique em + Conectar para tentar de novo."}
        except Exception as e:
            if not sess["cancelled"]:
                result = {"ok": False, "error": str(e)[:120]}
        finally:
            with _login_lock:
                if _active_login is sess:
                    _active_login = None
            shutil.rmtree(tmp_dir, ignore_errors=True)
            if result is not None and on_complete and not sess["cancelled"]:
                try:
                    on_complete(result)
                except Exception:
                    pass

    threading.Thread(target=_watcher, daemon=True).start()
    return {"ok": True, "url": url, "copied": copied}


def connect_new_codex_account() -> dict:
    return start_codex_login()


def activate_codex_account(uid: str) -> dict:
    """Copy a saved codex profile to ~/.codex/auth.json for 1-click switching."""
    with _collect_lock:
        return _activate_codex_account(uid)


def _activate_codex_account(uid: str) -> dict:
    raw_id = uid.removeprefix("codex:")
    profiles, _ = _discover_codex_profiles()
    entry = profiles.get(raw_id)
    if not entry:
        return {"ok": False, "error": "Perfil não encontrado"}
    _, auth_data = entry
    try:
        ensure_dirs()
        if CODEX_ACTIVE_AUTH.exists():
            shutil.copy2(CODEX_ACTIVE_AUTH, DATA_DIR / "last-codex-auth.bak.json")
        CODEX_ACTIVE_AUTH.parent.mkdir(parents=True, exist_ok=True)
        save_json(CODEX_ACTIVE_AUTH, auth_data)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def remove_codex_account(uid: str) -> dict:
    """Remove a saved inactive Codex profile from codex-profiles."""
    with _collect_lock:
        return _remove_codex_account(uid)


def _remove_codex_account(uid: str) -> dict:
    raw_id = uid.removeprefix("codex:")
    profiles, active_key = _discover_codex_profiles()
    if raw_id == active_key:
        return {"ok": False, "error": "Não é possível remover a conta ativa no T3"}
    entry = profiles.get(raw_id)
    if not entry:
        return {"ok": False, "error": "Perfil não encontrado"}
    path, _ = entry
    try:
        if path.parent.resolve() != CODEX_PROFILES_DIR.resolve():
            return {"ok": False, "error": "Conta gerenciada pelo T3 Code"}
        if path.exists():
            path.unlink()
        cache = load_cache()
        if uid in (cache.get("accounts") or {}):
            del cache["accounts"][uid]
            save_cache(cache)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


# ---------------------------------------------------------------------------
# 2. GOOGLE AI PRO / ANTIGRAVITY
# ---------------------------------------------------------------------------

def _extract_remaining_fraction(bucket: dict, reset_at: str | None) -> float | None:
    remaining_data = bucket.get("remaining")
    if not isinstance(remaining_data, dict):
        remaining_data = {}
    remaining = bucket.get("remainingFraction", remaining_data.get("remainingFraction"))
    if remaining is None:
        # Proto3 JSON omits 0.0; when resetTime is present, an omitted fraction means 0% remaining (100% used).
        return 0.0 if reset_at else None
    if type(remaining) not in (int, float) or not 0 <= remaining <= 1:
        return None
    return float(remaining)


def _gemini_summary_quotas(summary: dict) -> tuple[dict | None, dict | None]:
    quotas_5h = []
    quotas_weekly = []
    for group in summary.get("groups") or []:
        name = str(group.get("displayName") or "")
        for bucket in group.get("buckets") or []:
            bucket_id = str(bucket.get("bucketId") or "").lower()
            window = str(bucket.get("window") or "").lower()
            if window not in ("5h", "weekly") or bucket_id.startswith("3p-"):
                continue
            if "gemini" not in name.lower() and not bucket_id.startswith("gemini-"):
                continue
            remaining_data = bucket.get("remaining")
            if not isinstance(remaining_data, dict):
                remaining_data = {}
            reset_at = bucket.get("resetTime") or remaining_data.get("resetTime")
            remaining = _extract_remaining_fraction(bucket, reset_at)
            if remaining is None:
                continue
            used = round(max(0.0, min(100.0, (1.0 - remaining) * 100.0)), 1)
            if window == "5h":
                quotas_5h.append({
                    "used_percent": used,
                    "reset_at": reset_at,
                    "tooltip": f"{name or 'Gemini'} 5h: {used:.0f}% usado",
                    "source": "gemini-5h",
                })
            else:
                quotas_weekly.append({
                    "used_percent": used,
                    "reset_at": reset_at,
                    "tooltip": f"{name or 'Gemini'} semanal: {used:.0f}% usado",
                    "source": "gemini-weekly",
                })
    win5 = max(quotas_5h, key=lambda q: q["used_percent"], default=None)
    winw = max(quotas_weekly, key=lambda q: q["used_percent"], default=None)
    return win5, winw


def _gemini_weekly_quota(summary: dict) -> dict | None:
    _, winw = _gemini_summary_quotas(summary)
    return winw


def _t3_antigravity_labels() -> dict[str, str]:
    """Map T3 Code Antigravity directory hashes (sha256 of instance id) to their displayName."""
    settings = load_json(T3_SETTINGS, None)
    if not isinstance(settings, dict):
        return {}
    raw_instances = settings.get("providerInstances")
    if not isinstance(raw_instances, dict):
        return {}
    labels: dict[str, str] = {}
    for inst_id, inst in raw_instances.items():
        if not isinstance(inst, dict):
            continue
        driver = str(inst.get("driver") or inst.get("driverKind") or "").lower()
        if driver != "antigravity" and not str(inst_id).lower().startswith("antigravity"):
            continue
        display_name = str(inst.get("displayName") or "").strip()
        if not display_name:
            continue
        digest = hashlib.sha256(str(inst_id).encode("utf-8")).hexdigest()
        labels[digest] = display_name
    return labels


def _fetch_one_antigravity(sub_dir: pathlib.Path, cfg: dict, cache: dict, t3_label: str = "") -> dict | None:
    tok_file = sub_dir / "antigravity-acp" / "antigravity-oauth-token"
    if not tok_file.exists():
        return None
    try:
        d = json.loads(tok_file.read_text(encoding="utf-8"))
    except Exception:
        return None

    email = d.get("id_token_email") or sub_dir.name[:10]
    uid = f"ag:{email}"
    label = cfg.get("aliases", {}).get(uid) or t3_label or _short_email(email)
    tok = d.get("token") or {}
    access = tok.get("access_token") if isinstance(tok, dict) else None

    if not access:
        # The account is still signed in on T3 but its token file carries no usable access token:
        # keep it visible (last reading, if any) instead of dropping it from the list.
        note = "Sem token (abra esta conta no T3)"
        cached = (cache.get("accounts") or {}).get(uid)
        if cached:
            out = dict(cached)
            out["label"] = label
            out["stale"] = True
            out["status_note"] = note
            return out
        return {
            "id": uid,
            "provider": "antigravity",
            "label": label,
            "email": email,
            "subtitle": _short_email(email),
            "is_active": False,
            "stale": True,
            "status_note": note,
            "window_5h": None,
            "window_weekly": None,
        }

    headers = {
        "Authorization": f"Bearer {access}",
        "Content-Type": "application/json",
        "User-Agent": AG_USER_AGENT,
    }

    win5 = None
    winw = None
    err_note = None

    # Antigravity tracks real Gemini usage on the daily hosts; AG_PROD_HOST returns unused placeholder quotas.
    for host in (AG_SANDBOX_HOST, AG_DAILY_HOST):
        try:
            _, lc = _http_json(
                f"{host}/v1internal:loadCodeAssist",
                headers,
                method="POST",
                payload={"metadata": {"ideType": "ANTIGRAVITY"}},
                timeout=10,
            )
            proj = lc.get("cloudaicompanionProject") or "aicode-consumers"

            try:
                _, qs = _http_json(
                    f"{host}/v1internal:retrieveUserQuotaSummary",
                    headers,
                    method="POST",
                    payload={"project": proj},
                    timeout=10,
                )
                s5, sw = _gemini_summary_quotas(qs)
                if s5 is None and sw is None and AG_USER_AGENT_FALLBACK != AG_USER_AGENT:
                    fb_headers = dict(headers, **{"User-Agent": AG_USER_AGENT_FALLBACK})
                    _, qs_fb = _http_json(
                        f"{host}/v1internal:retrieveUserQuotaSummary",
                        fb_headers,
                        method="POST",
                        payload={"project": proj},
                        timeout=10,
                    )
                    s5, sw = _gemini_summary_quotas(qs_fb)
                if s5 is not None:
                    win5 = s5
                if sw is not None:
                    winw = sw
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise
            except Exception:
                pass

            # Fallback to per-model buckets if summary did not return gemini-5h.
            # Accounts on weekly-only tiers return 7-day resetTime here, so do not mislabel them as 5h.
            if win5 is None:
                _, rq = _http_json(
                    f"{host}/v1internal:retrieveUserQuota",
                    headers,
                    method="POST",
                    payload={"project": proj},
                    timeout=10,
                )
                gemini_buckets = []
                for b in rq.get("buckets") or []:
                    if not str(b.get("modelId", "")).startswith("gemini-"):
                        continue
                    rem = _extract_remaining_fraction(b, b.get("resetTime"))
                    if rem is not None:
                        gemini_buckets.append((rem, b))
                if gemini_buckets:
                    rem, worst = min(gemini_buckets, key=lambda item: item[0])
                    used = round(max(0.0, min(100.0, (1.0 - rem) * 100.0)), 1)
                    reset_time = worst.get("resetTime")
                    if _reset_is_weekly(reset_time):
                        if winw is None:
                            winw = {
                                "used_percent": used,
                                "reset_at": reset_time,
                                "tooltip": f"Gemini semanal: {used:.0f}% usado ({worst.get('modelId')})",
                                "source": "gemini-weekly",
                            }
                    else:
                        win5 = {
                            "used_percent": used,
                            "reset_at": reset_time,
                            "tooltip": f"Gemini 5h: {used:.0f}% usado ({worst.get('modelId')})",
                        }

            if win5 is not None or winw is not None:
                err_note = None
                break
        except urllib.error.HTTPError as e:
            if e.code == 401:
                err_note = "Abra esta conta no T3 para renovar"
                break
            err_note = f"HTTP {e.code}"
        except Exception:
            err_note = "Sem conexão"

    if win5 is not None or winw is not None:
        rec = {
            "id": uid,
            "provider": "antigravity",
            "label": label,
            "email": email,
            "subtitle": _short_email(email),
            "is_active": False,
            "stale": False,
            "status_note": "",
            "window_5h": win5,
            "window_weekly": winw,
        }
        _cache_set_account(cache, uid, rec)
        return rec

    cached = (cache.get("accounts") or {}).get(uid)
    if cached:
        out = dict(cached)
        out["label"] = label
        out["stale"] = True
        out["status_note"] = err_note or "Expirada"
        if (out.get("window_weekly") or {}).get("source") != "gemini-weekly":
            out["window_weekly"] = None
        return out

    return {
        "id": uid,
        "provider": "antigravity",
        "label": label,
        "email": email,
        "subtitle": _short_email(email),
        "is_active": False,
        "stale": True,
        "status_note": err_note or "Sem dados",
        "window_5h": None,
        "window_weekly": None,
    }


# ---------------------------------------------------------------------------
# 3. CLAUDE (1 ACCOUNT, RATE-LIMIT SAFE)
# ---------------------------------------------------------------------------

def _fetch_claude(cfg: dict, cache: dict, force: bool = False) -> list[dict]:
    if not CLAUDE_CREDS.exists():
        return []
    try:
        creds = json.loads(CLAUDE_CREDS.read_text(encoding="utf-8"))
    except Exception:
        return []

    oauth = creds.get("claudeAiOauth") or {}
    access = oauth.get("accessToken")
    if not access:
        return []

    uid = "claude:default"
    sub_type = (oauth.get("subscriptionType") or "pro").capitalize()
    label = cfg.get("aliases", {}).get(uid) or f"Claude {sub_type}"
    with _lock:
        meta = cache.setdefault("meta", {})
        last_ts = float(meta.get("claude_last_fetch") or 0)
        # Throttle on every attempt, not only on successes: a failing endpoint (401/5xx) was
        # otherwise hit on every 60 s poll, which is exactly what earns the 429.
        last_try = max(last_ts, float(meta.get("claude_last_attempt") or 0))
        last_err = str(meta.get("claude_last_error") or "")
        backoff_until = float(meta.get("claude_backoff_until") or 0)
        cached = (cache.get("accounts") or {}).get(uid)
    now = time.time()

    def _served(note: str = "") -> list[dict]:
        if cached:
            out = dict(cached)
            out["label"] = label
            if note:
                out["stale"] = True
                out["status_note"] = note
            return [out]
        return [{
            "id": uid,
            "provider": "claude",
            "label": label,
            "email": "",
            "subtitle": f"Plano {sub_type}",
            "is_active": True,
            "stale": True,
            "status_note": note or "Sem dados",
            "window_5h": None,
            "window_weekly": None,
        }]

    # Claude Code renews its own access token when it runs; with an expired one the API only returns 401.
    # The credentials watcher in app.py refreshes the widget as soon as Claude Code rewrites the file.
    expires_ms = oauth.get("expiresAt")
    if isinstance(expires_ms, (int, float)) and expires_ms / 1000 < now:
        return _served("Token vencido (abra o Claude Code)")

    cached_reset_passed = bool(
        cached and (_is_window_expired(cached.get("window_5h")) or _is_window_expired(cached.get("window_weekly")))
    )
    min_gap = CLAUDE_FORCE_MIN_SEC if (force or cached_reset_passed) else CLAUDE_MIN_POLL_SEC
    if now < backoff_until:
        return _served("Limite de consultas (cache)")
    if (now - last_try) < min_gap:
        return _served(last_err)

    with _lock:
        cache.setdefault("meta", {})["claude_last_attempt"] = now

    err_note = None
    data = None
    try:
        _, data = _http_json(
            CLAUDE_USAGE_URL,
            {
                "Authorization": f"Bearer {access}",
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": "claude-code/2.0",
            },
            timeout=12,
        )
        with _lock:
            cache.setdefault("meta", {})["claude_last_fetch"] = now
            cache.setdefault("meta", {})["claude_backoff_until"] = 0
    except urllib.error.HTTPError as e:
        if e.code == 429:
            with _lock:
                cache.setdefault("meta", {})["claude_backoff_until"] = now + 300
            err_note = "Limite de consultas (cache)"
        elif e.code == 401:
            err_note = "Sessão expirada (abra o Claude Code)"
        else:
            err_note = f"HTTP {e.code}"
    except Exception:
        err_note = "Sem conexão"
    with _lock:
        cache.setdefault("meta", {})["claude_last_error"] = "" if data else (err_note or "")

    if data:
        fh = data.get("five_hour") or {}
        sd = data.get("seven_day") or {}
        fh_pct = fh.get("utilization")
        fh_rst = fh.get("resets_at")
        sd_pct = sd.get("utilization")
        sd_rst = sd.get("resets_at")
        for lim in data.get("limits") or []:
            if not isinstance(lim, dict):
                continue
            if fh_pct is None and (lim.get("kind") == "session" or lim.get("group") == "session"):
                fh_pct = lim.get("percent")
                fh_rst = lim.get("resets_at")
            elif sd_pct is None and lim.get("kind") == "weekly_all":
                sd_pct = lim.get("percent")
                sd_rst = lim.get("resets_at")
        rec = {
            "id": uid,
            "provider": "claude",
            "label": label,
            "email": "",
            "subtitle": f"Plano {sub_type}",
            "is_active": True,
            "stale": False,
            "status_note": "",
            "window_5h": {
                "used_percent": fh_pct,
                "reset_at": fh_rst,
                "tooltip": f"Sessão 5h: {fh_pct}%",
            }
            if fh_pct is not None
            else None,
            "window_weekly": {
                "used_percent": sd_pct,
                "reset_at": sd_rst,
                "tooltip": f"Semanal 7d: {sd_pct}%",
            }
            if sd_pct is not None
            else None,
        }
        _cache_set_account(cache, uid, rec)
        return [rec]

    if cached:
        out = dict(cached)
        out["label"] = label
        out["stale"] = True
        out["status_note"] = err_note or ""
        return [out]

    return [
        {
            "id": uid,
            "provider": "claude",
            "label": label,
            "email": "",
            "subtitle": f"Plano {sub_type}",
            "is_active": True,
            "stale": True,
            "status_note": err_note or "Sem dados",
            "window_5h": None,
            "window_weekly": None,
        }
    ]


# ---------------------------------------------------------------------------
# 4. OPENCODE GO (1 ACCOUNT, READ-ONLY SQLITE + OFFICIAL ENDPOINT)
# ---------------------------------------------------------------------------

def _read_opencode_go_key() -> str | None:
    if not OPENCODE_DB.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True, timeout=3)
        rows = con.execute(
            "SELECT value FROM credential WHERE integration_id = 'opencode-go' AND active = 1 ORDER BY time_updated DESC LIMIT 1"
        ).fetchall()
        con.close()
        if not rows:
            return None
        val = json.loads(rows[0][0])
        return val.get("key") or val.get("apiKey") or val.get("token")
    except Exception:
        return None


def _fetch_opencode(cfg: dict, cache: dict) -> list[dict]:
    key = _read_opencode_go_key()
    if not key:
        return []

    uid = "opencode:go"
    label = cfg.get("aliases", {}).get(uid) or "OpenCode Go"
    data = None
    err_note = None
    try:
        _, data = _http_json(
            OPENCODE_USAGE_URL,
            {"Authorization": f"Bearer {key}", "User-Agent": "ai-quota-widget/1.0"},
            timeout=12,
        )
    except urllib.error.HTTPError as e:
        err_note = f"HTTP {e.code}"
    except Exception:
        err_note = "Sem conexão"

    if data and isinstance(data.get("usage"), dict):
        u = data["usage"]
        rolling = u.get("rolling") or {}
        weekly = u.get("weekly") or {}
        monthly = u.get("monthly") or {}
        monthly_pct = monthly.get("percent")
        monthly_blocked = bool(
            (isinstance(monthly_pct, (int, float)) and round(monthly_pct) >= 100)
            or (monthly.get("status") not in (None, "", "ok"))
        )
        subtitle = f"Mensal: {monthly_pct}%" if monthly_pct is not None else "OpenCode Zen Go"

        rec = {
            "id": uid,
            "provider": "opencode",
            "label": label,
            "email": "",
            "subtitle": subtitle,
            "is_active": True,
            "stale": False,
            "status_note": "",
            "monthly_blocked": monthly_blocked,
            "monthly_reset_at": monthly.get("resetsAt"),
            "window_5h": {
                "used_percent": rolling.get("percent"),
                "reset_at": rolling.get("resetsAt"),
                "tooltip": f"Rolling 5h: {rolling.get('percent')}%",
            }
            if rolling.get("percent") is not None
            else None,
            "window_weekly": {
                "used_percent": weekly.get("percent"),
                "reset_at": weekly.get("resetsAt"),
                "tooltip": f"Semanal: {weekly.get('percent')}% (Mensal: {monthly_pct}%)",
            }
            if weekly.get("percent") is not None
            else None,
        }
        _cache_set_account(cache, uid, rec)
        return [rec]

    cached = (cache.get("accounts") or {}).get(uid)
    if cached:
        out = dict(cached)
        out["label"] = label
        out["stale"] = True
        out["status_note"] = err_note or "Offline"
        return [out]

    return [
        {
            "id": uid,
            "provider": "opencode",
            "label": label,
            "email": "",
            "subtitle": "OpenCode Zen Go",
            "is_active": True,
            "stale": True,
            "status_note": err_note or "Sem dados",
            "window_5h": None,
            "window_weekly": None,
        }
    ]


# ---------------------------------------------------------------------------
# AGGREGATOR
# ---------------------------------------------------------------------------

def _custom_window(window):
    if not isinstance(window, dict):
        return None
    used = window.get("used_percent")
    if type(used) not in (int, float) or not 0 <= used <= 100:
        return None
    reset = window.get("reset_at")
    return {"used_percent": used, "reset_at": reset if isinstance(reset, str) else None}


def _custom_sources(cfg):
    groups = []
    accounts = []
    for slug, source in cfg["custom_providers"].items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", slug) or not isinstance(source, dict):
            continue
        filename = source.get("file")
        if not isinstance(filename, str) or not filename.strip():
            continue

        key = f"custom:{slug}"
        title = str(source.get("name") or slug)[:80]
        primary = str(source.get("primary_label") or "Principal")[:24]
        secondary = str(source.get("secondary_label") or "")[:24]
        path = DATA_DIR / pathlib.Path(filename).expanduser()
        entries = load_json(path, None)
        groups.append({
            "key": key,
            "title": title,
            "short_label": str(source.get("short_label") or title.upper()[:3])[:4],
            "primary_label": primary,
            "secondary_label": secondary,
            "read_error": not isinstance(entries, list),
        })
        if not isinstance(entries, list):
            continue

        seen = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            identifier = entry.get("id")
            if not isinstance(identifier, str) or not identifier or identifier in seen:
                continue
            seen.add(identifier)
            uid = f"{key}:{identifier}"
            windows = [_custom_window(entry.get("primary")), _custom_window(entry.get("secondary")) if secondary else None]
            stale = entry.get("stale") is True
            for window in windows:
                if window and window["reset_at"]:
                    try:
                        reset = datetime.fromisoformat(window["reset_at"])
                        if reset.tzinfo is None:
                            window["reset_at"] = None
                        elif reset <= datetime.now(timezone.utc):
                            stale = True
                    except ValueError:
                        window["reset_at"] = None
            accounts.append({
                "id": uid,
                "provider": key,
                "label": str(cfg["aliases"].get(uid) or entry.get("label") or identifier),
                "stale": stale,
                "window_5h": windows[0],
                "window_weekly": windows[1],
            })
    return groups, accounts


def _discover_antigravity_dirs() -> list[pathlib.Path]:
    if not T3_ANTIGRAVITY_ROOT.is_dir():
        return []
    by_email: dict[str, tuple[float, float, pathlib.Path]] = {}
    for sub in sorted(p for p in T3_ANTIGRAVITY_ROOT.iterdir() if p.is_dir()):
        tok_file = sub / "antigravity-acp" / "antigravity-oauth-token"
        if not tok_file.exists():
            continue
        try:
            d = json.loads(tok_file.read_text(encoding="utf-8"))
            email = str(d.get("id_token_email") or sub.name).strip().lower()
            tok = d.get("token") or {}
            exp_ts = 0.0
            exp_raw = tok.get("expiry") if isinstance(tok, dict) else None
            if isinstance(exp_raw, str) and exp_raw:
                try:
                    exp_ts = datetime.fromisoformat(exp_raw.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    pass
            mtime = tok_file.stat().st_mtime
            prev = by_email.get(email)
            if prev is None or (exp_ts, mtime) > (prev[0], prev[1]):
                by_email[email] = (exp_ts, mtime, sub)
        except Exception:
            continue
    return [entry[2] for entry in by_email.values()]


def collect_all(force: bool = False) -> dict:
    with _collect_lock:
        return _collect_all(force)


def _collect_all(force: bool = False) -> dict:
    cfg = load_config()
    cache = load_cache()
    enabled = cfg["enabled_providers"]

    if "codex" in enabled:
        codex_profiles, active_codex_id, codex_meta = _discover_codex_profiles_detailed()
    else:
        codex_profiles, active_codex_id, codex_meta = {}, None, {}
    ag_dirs = _discover_antigravity_dirs() if "antigravity" in enabled else []
    ag_labels = _t3_antigravity_labels() if ag_dirs else {}

    results_codex = []
    results_ag = []
    results_claude = []
    results_opencode = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        f_codex = [
            pool.submit(
                _fetch_one_codex,
                acc_id,
                path,
                auth_data,
                acc_id == active_codex_id,
                cfg,
                cache,
                (codex_meta.get(acc_id) or {}).get("display_name", ""),
                bool((codex_meta.get(acc_id) or {}).get("has_own_instance", False)),
            )
            for acc_id, (path, auth_data) in codex_profiles.items()
        ]
        f_ag = [pool.submit(_fetch_one_antigravity, d, cfg, cache, ag_labels.get(d.name, "")) for d in ag_dirs]
        f_claude = pool.submit(_fetch_claude, cfg, cache, force) if "claude" in enabled else None
        f_oc = pool.submit(_fetch_opencode, cfg, cache) if "opencode" in enabled else None

        for f in f_codex:
            r = f.result()
            if r:
                results_codex.append(r)
        for f in f_ag:
            r = f.result()
            if r:
                results_ag.append(r)
        results_claude = (f_claude.result() or []) if f_claude else []
        results_opencode = (f_oc.result() or []) if f_oc else []

    # Prune stale/legacy cache entries for enabled providers (e.g. pre-__user- duplicate keys)
    cached_accounts = cache.setdefault("accounts", {})
    if "codex" in enabled:
        live_codex_ids = {r["id"] for r in results_codex}
        for k in list(cached_accounts.keys()):
            if k.startswith("codex:") and k not in live_codex_ids:
                del cached_accounts[k]
    if "antigravity" in enabled:
        live_ag_ids = {r["id"] for r in results_ag}
        for k in list(cached_accounts.keys()):
            if k.startswith("ag:") and k not in live_ag_ids:
                del cached_accounts[k]

    # Sort ChatGPT accounts by lowest bottleneck usage (max of 5h and weekly), active first on ties
    def _codex_sort_key(a: dict):
        w5 = a["window_5h"]["used_percent"] if (a.get("window_5h") and a["window_5h"].get("used_percent") is not None) else 999
        ww = a["window_weekly"]["used_percent"] if (a.get("window_weekly") and a["window_weekly"].get("used_percent") is not None) else 999
        bottleneck = max(w5, ww)
        return (1 if a.get("stale") else 0, bottleneck, 0 if a.get("is_active") else 1, a.get("label", "").lower())

    results_codex.sort(key=_codex_sort_key)
    results_ag.sort(key=lambda a: a.get("label", "").lower())

    save_cache(cache)
    custom_groups, custom_accounts = _custom_sources(cfg)

    return {
        "accounts": results_codex + results_ag + results_claude + results_opencode + custom_accounts,
        "custom_groups": custom_groups,
        "config": cfg,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


if __name__ == "__main__":
    state = collect_all(force=False)
    print(f"Total accounts: {len(state['accounts'])}")
    for a in state["accounts"]:
        w5 = a["window_5h"]["used_percent"] if a.get("window_5h") else None
        ww = a["window_weekly"]["used_percent"] if a.get("window_weekly") else None
        print(f"  [{a['provider']:11s}] {a['label']:16s} | 5h={w5} | sem={ww} | stale={a['stale']} | {a['status_note'] or a['subtitle']}")
