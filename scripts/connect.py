#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
coros-connect —— 一键连接 COROS（高驰）MCP
用法:
  python3 connect.py --serve    打开高驰官方登录网页，在浏览器里完成授权
  python3 connect.py --check    检查现有连接是否可用
  python3 connect.py --verify   打印账号信息与最近一次运动，确认数据通

连接结果保存在 ~/.workbuddy/coros-running-coach/coros_token.json
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

# 官方网关会按地区发现实际的 OAuth / MCP 服务；不要把地区域名写死。
DEFAULT_GATEWAY_URL = "https://mcp.coros.com"
AUTH_BASE = DEFAULT_GATEWAY_URL
MCP_URL = f"{AUTH_BASE}/mcp"
TOKEN_URL = f"{AUTH_BASE}/oauth2/token"
REGISTER_URL = f"{AUTH_BASE}/connect/register"
LOGIN_SESSIONS_URL = f"{AUTH_BASE}/api/v1/cli/login-sessions"
# 这是注册给 OAuth 服务的回调标识，仅用于校验授权码响应，不启动监听端口。
LOGIN_REDIRECT_URI = "http://127.0.0.1:43123/callback"
SCOPE = "openid offline_access mcp.tools"
LOGIN_TIMEOUT = 300
CLIENT_NAME = "COROS Running Coach Local"

HOME = os.path.expanduser("~")
DATA_DIR = os.environ.get("COROS_DATA_DIR") or os.path.join(HOME, ".workbuddy", "coros-running-coach")
TOKEN_FILE = os.path.join(DATA_DIR, "coros_token.json")
CLIENT_FILE = os.path.join(DATA_DIR, "coros_client.json")
PROFILE_FILE = os.path.join(DATA_DIR, "profile.json")
os.makedirs(DATA_DIR, exist_ok=True)

# 2.3.1 只读白名单：以下工具会写入用户高驰账号或涉及敏感生理数据，
# 默认一律拦截，必须显式 --allow-write 且事先取得用户明确同意。
WRITE_TOOLS = {
    "uploadRouteFile", "createScheduledWorkout", "updateScheduledWorkout",
    "createTrainingPlan", "updateTrainingPlan", "createSingleWorkout",
    "scheduleWorkout", "updateWorkoutDetails",
}
SENSITIVE_TOOLS = {"queryMenstruationCycles"}

_TOKEN_LOCK = threading.RLock()
_GATEWAY_BASE = None


# ---------------------------------------------------------------- 基础
def log(msg):
    print(msg, flush=True)


def _configure_utf8_streams():
    """避免 Windows 重定向/捕获输出时中文和 ° 符号因代码页不一致而损坏。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


_configure_utf8_streams()


def env_flag(name):
    return os.environ.get("COROS_" + name, "").strip()


def _set_gateway(base):
    """使用通过 HTTPS 校验的 COROS 网关，并同步 OAuth 与 MCP 地址。"""
    global AUTH_BASE, MCP_URL, TOKEN_URL, REGISTER_URL, LOGIN_SESSIONS_URL, _GATEWAY_BASE
    try:
        parsed = urllib.parse.urlsplit(base)
        if (parsed.scheme != "https" or not parsed.hostname
                or not (parsed.hostname == "coros.com" or parsed.hostname.endswith(".coros.com"))
                or parsed.username or parsed.password or parsed.port not in (None, 443)
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("not an official COROS HTTPS origin")
        origin = f"https://{parsed.hostname}"
    except (AttributeError, TypeError, ValueError):
        raise McpError("COROS 网关地址无效，必须是官方 HTTPS 域名") from None
    if origin == AUTH_BASE:
        _GATEWAY_BASE = origin
        return origin
    AUTH_BASE = origin
    MCP_URL = f"{origin}/mcp"
    TOKEN_URL = f"{origin}/oauth2/token"
    REGISTER_URL = f"{origin}/connect/register"
    LOGIN_SESSIONS_URL = f"{origin}/api/v1/cli/login-sessions"
    _GATEWAY_BASE = origin
    return origin


def resolve_gateway():
    """读取官方发现文档（或 COROS_ISSUER_URL），让不同地区共用同一套登录流程。"""
    if _GATEWAY_BASE is not None:
        return _GATEWAY_BASE
    override = os.environ.get("COROS_ISSUER_URL") or os.environ.get("MCP_ISSUER_URL")
    if override:
        return _set_gateway(override.rstrip("/"))
    issuer = DEFAULT_GATEWAY_URL
    try:
        req = urllib.request.Request(
            f"{DEFAULT_GATEWAY_URL}/.well-known/openid-configuration",
            headers={"Accept": "application/json"}, method="GET")
        with urllib.request.urlopen(req, timeout=8) as r:
            if getattr(r, "status", 200) == 200:
                payload = json.loads(r.read().decode("utf-8"))
                if isinstance(payload, dict) and isinstance(payload.get("issuer"), str):
                    issuer = payload["issuer"]
    except (urllib.error.URLError, OSError, ValueError):
        # 同官方客户端：发现接口暂时不可用时回落到官方网关地址。
        pass
    return _set_gateway(issuer.rstrip("/"))


def post_json(url, payload=None, headers=None, form=False, timeout=25):
    hdr = {"Accept": "application/json"}
    data = None
    if payload is not None:
        if form:
            data = urllib.parse.urlencode(payload).encode()
            hdr["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(payload).encode()
            hdr["Content-Type"] = "application/json"
    hdr.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdr, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", errors="replace").strip()[:300]
        except Exception:
            detail = ""
        err = McpError(f"高驰服务请求失败（HTTP {e.code}）{detail or ''}")
        err.http_status = e.code
        raise err from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise McpError(f"暂时无法连接高驰服务：{e}") from None


def pkce_pair():
    v = base64.urlsafe_b64encode(secrets.token_bytes(48)).decode().rstrip("=")
    c = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("=")
    return v, c


def _required_text(payload, field):
    value = payload.get(field) if isinstance(payload, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise McpError(f"高驰服务返回的数据缺少 {field}")
    return value


def _use_token_gateway(tok):
    """旧令牌没有地区信息时回退到发现流程；新令牌固定用签发它的网关。"""
    issuer = tok.get("issuer") if isinstance(tok, dict) else None
    return _set_gateway(issuer) if isinstance(issuer, str) and issuer else resolve_gateway()


# ---------------------------------------------------------------- 令牌
def load_token():
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_token(tok):
    if not isinstance(tok, dict) or not tok.get("access_token"):
        raise ValueError("令牌数据无效：缺少 access_token")
    with _TOKEN_LOCK:
        _write_json_atomic(TOKEN_FILE, tok, private=True)


def _write_json_atomic(path, data, private=False):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        if private:
            try:
                os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _token_set(payload, client_id, previous=None):
    """规范化官方 OAuth 响应。刷新时可能不返回新的 refresh_token。"""
    access = _required_text(payload, "access_token")
    previous = previous if isinstance(previous, dict) else {}
    refresh = payload.get("refresh_token") or previous.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise McpError("高驰令牌响应缺少 refresh_token")
    try:
        expires_in = float(payload.get("expires_in", 3600))
    except (TypeError, ValueError):
        expires_in = 3600
    if not (0 < expires_in <= 365 * 86400):
        expires_in = 3600
    token_type = str(payload.get("token_type") or "Bearer")
    if token_type.lower() != "bearer":
        raise McpError("高驰令牌类型不是 Bearer，无法使用")
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_at_epoch": int(time.time() + expires_in),
        "token_type": "Bearer",
        "scope": str(payload.get("scope") or previous.get("scope") or SCOPE),
        "client_id": client_id,
        "issuer": AUTH_BASE,
    }


def refresh_token(tok):
    if not isinstance(tok, dict) or not tok.get("refresh_token"):
        return None
    with _TOKEN_LOCK:
        try:
            _use_token_gateway(tok)
        except McpError as e:
            log(f"[WARN] 令牌的授权网关无效：{e}")
            return None
        # 另一个线程可能已经续期成功，避免用旧的 refresh_token 再换一次。
        disk = load_token()
        if disk and disk.get("access_token") != tok.get("access_token"):
            return disk
        client_id = tok.get("client_id")
        if not client_id:
            try:
                with open(CLIENT_FILE, encoding="utf-8") as f:
                    c = json.load(f)
                client_id = c["client_id"]
            except (OSError, ValueError, KeyError, TypeError):
                client_id = None
        if not isinstance(client_id, str) or not client_id:
            log("[WARN] 客户端注册信息缺失或损坏，无法自动续期")
            return None
        try:
            payload = post_json(TOKEN_URL, {
                "grant_type": "refresh_token",
                "refresh_token": tok["refresh_token"],
                "client_id": client_id,
            }, form=True)
        except McpError as e:
            log(f"[WARN] 自动续期请求失败：{str(e)[:180]}")
            return None
        try:
            new = _token_set(payload, client_id, tok)
        except McpError:
            log("[WARN] 自动续期返回的数据无效")
            return None
        try:
            save_token(new)
        except OSError as e:
            log(f"[WARN] 续期后的令牌保存失败：{e}")
            return None
        return new


# ---------------------------------------------------------------- MCP
def unwrap_text(txt):
    """MCP 有时把结果再包一层 JSON 字符串，这里解掉，保证换行是真换行。"""
    s = (txt or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            out = json.loads(s)
            if isinstance(out, str):
                return out
        except Exception:
            pass
    return txt


def guard_tool(name, allow_write):
    """2.3.1：所有取数路径统一经过这里，写工具/敏感工具默认拦截。"""
    if name in WRITE_TOOLS and not allow_write:
        log(f"[BLOCKED] {name} 会写入你的高驰账号（创建/修改训练计划、课表或上传路线）。")
        log("必须先向用户说明并取得明确同意，再加 --allow-write 执行。")
        return False
    if name in SENSITIVE_TOOLS and not allow_write:
        log(f"[BLOCKED] {name} 涉及敏感生理数据，需用户明确同意后加 --allow-write。")
        return False
    return True


class McpError(RuntimeError):
    pass


class McpAuthError(McpError):
    pass


AUTH_ERROR_HINTS = (
    "401", "unauthorized", "invalid_token", "invalid token",
    "token expired", "token has expired", "expired token", "access token is invalid",
)


def _is_auth_error_text(text):
    low = (text or "").lower()
    return any(h in low for h in AUTH_ERROR_HINTS)


def _decode_mcp_messages(raw):
    """解码 MCP Streamable HTTP 响应：兼容 application/json 与 text/event-stream。"""
    text = (raw or "").strip()
    if not text:
        raise McpError("MCP 返回空响应")
    messages = []
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except ValueError as e:
            raise McpError(f"MCP 返回的不是合法 JSON：{e}")
        return data if isinstance(data, list) else [data]

    data_lines = []

    def flush():
        if not data_lines:
            return
        payload = "\n".join(data_lines)
        data_lines.clear()
        try:
            msg = json.loads(payload)
        except ValueError:
            return
        if isinstance(msg, list):
            messages.extend(msg)
        else:
            messages.append(msg)

    for line in text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif not line.strip():
            flush()
    flush()
    if not messages:
        raise McpError("MCP 的 SSE 响应中没有可解析的数据")
    return messages


def _result_from_messages(messages):
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("error") is not None:
            err = msg["error"]
            if isinstance(err, dict):
                code = err.get("code", "")
                txt = str(err.get("message") or err)
            else:
                code, txt = "", str(err)
            if str(code) == "401" or _is_auth_error_text(txt):
                raise McpAuthError(f"MCP 认证失败 {code}：{txt}")
            raise McpError(f"MCP 错误 {code}：{txt}")
        if "result" in msg:
            return msg["result"]
    raise McpError("MCP 响应缺少 result")


class Mcp:
    def __init__(self, token, allow_write=False):
        self.token_data = dict(token) if isinstance(token, dict) else {"access_token": token}
        self.token = self.token_data.get("access_token")
        if not self.token:
            raise McpAuthError("令牌无效：缺少 access_token")
        self.allow_write = allow_write
        _use_token_gateway(self.token_data)
        self._initialized = False

    def _renew(self):
        new = refresh_token(self.token_data)
        if not new or not new.get("access_token"):
            raise McpAuthError("令牌失效且无法自动续期，需要重新授权")
        self.token_data = dict(new)
        self.token = new["access_token"]
        self._initialized = False

    def _post_raw(self, payload, timeout):
        # 与官方客户端相同：不发送额外的协议头，也不依赖 MCP 会话保持。
        hdr = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.token}",
        }
        req = urllib.request.Request(MCP_URL, data=json.dumps(payload).encode(), headers=hdr, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", errors="replace").strip()[:200]
            except Exception:
                detail = ""
            if e.code == 401:
                raise McpAuthError("MCP HTTP 401 Unauthorized")
            raise McpError(f"MCP HTTP {e.code}：{detail or e.reason}")
        except OSError as e:
            raise McpError(f"无法连接 MCP：{e}")

    def _call(self, payload, timeout=40):
        for attempt in range(2):
            try:
                if not self._initialized:
                    raw = self._post_raw({
                        "jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": CLIENT_NAME, "version": "1.0.0"},
                        },
                    }, timeout)
                    result = _result_from_messages(_decode_mcp_messages(raw))
                    if not isinstance(result, dict):
                        raise McpError("MCP 初始化返回格式异常")
                    self._initialized = True
                raw = self._post_raw(payload, timeout)
                return _result_from_messages(_decode_mcp_messages(raw))
            except McpAuthError:
                if attempt == 0:
                    self._renew()
                    continue
                raise

    def tool(self, name, args=None):
        if not guard_tool(name, self.allow_write):
            raise PermissionError(f"tool blocked: {name}")
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": name, "arguments": args or {}}}
        for attempt in range(2):
            result = self._call(payload)
            if not isinstance(result, dict):
                raise McpError(f"工具 {name} 返回格式异常")
            content = result.get("content") or []
            txt = "\n".join(
                x.get("text", "") for x in content
                if isinstance(x, dict) and x.get("type") == "text"
            )
            if result.get("isError"):
                if attempt == 0 and _is_auth_error_text(txt):
                    self._renew()
                    continue
                raise McpError(f"工具 {name} 调用失败：{(txt or '').strip()[:300] or 'MCP 未返回错误详情'}")
            if not txt and result.get("structuredContent") is not None:
                return json.dumps(result["structuredContent"], ensure_ascii=False)
            return unwrap_text(txt)
        raise McpError(f"工具 {name} 调用失败")

    def whoami(self):
        txt = self.tool("queryUserInfo")
        return txt

    def list_tools(self):
        result = self._call({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            raise McpError("MCP tools/list 返回格式异常")
        return result["tools"]


def fetch_profile(token):
    """授权后立刻做一次真实读取，确认通道可用。失败不影响保存令牌。"""
    import datetime as _dt
    import re as _re
    out = {"who": "高驰账号已授权", "ok": False}
    try:
        m = Mcp(token)
        info = m.tool("queryUserInfo")
        if not (info or "").strip():
            raise McpError("账号资料返回为空")
        nick = _re.search(r"Nickname:\s*(.+)", info or "")
        if not nick or not nick.group(1).strip().strip('"').strip():
            raise McpError("账号资料中没有昵称，无法确认登录用户")
        hgt = _re.search(r"Height:\s*([\d.]+)", info or "")
        wgt = _re.search(r"Weight:\s*([\d.]+)", info or "")
        bits = [nick.group(1).strip().strip('"').strip()]
        if hgt and wgt:
            bits.append(f"{hgt.group(1)}cm · {wgt.group(1)}kg")
        out["who"] = " · ".join(bits)

        today = _dt.date.today()
        start = (today - _dt.timedelta(days=30)).strftime("%Y%m%d")
        rec = m.tool("querySportRecords", {
            "startDate": start, "endDate": today.strftime("%Y%m%d"),
            "sportTypeCodes": [100, 101, 102, 103], "limit": 30,
        })
        best = None
        hits = list(_re.finditer(r"^\s*\d+\.\s.*?—\s*(\d{4}-\d{2}-\d{2})", rec or "", _re.M))
        for i, h in enumerate(hits):
            end = hits[i + 1].start() if i + 1 < len(hits) else len(rec)
            seg = rec[h.start():end]
            dist = _re.search(r"Distance:\s*([\d.]+)\s*km", seg)
            if not dist:
                continue
            pace = _re.search(r"Average Pace:\s*([\d:]+)", seg)
            if best is None or h.group(1) > best[0]:
                best = (h.group(1), dist.group(1), pace.group(1) if pace else "")
        if best:
            line = f"{best[0][5:]} · {best[1]}km"
            if best[2]:
                line += f" · {best[2]}/km"
            out["rec"] = line
        out["ok"] = True
    except Exception as e:
        out["err"] = str(e)[:80]
    return out


def _no_redirect_request(url, headers=None):
    """只读取授权服务的重定向，不跟随到伪造的本机回调，也不访问该回调。"""
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(NoRedirect())
    try:
        return opener.open(req, timeout=25)
    except urllib.error.HTTPError as e:
        if e.code not in (302, 303):
            raise e
        return e


def _open_provider_browser(url):
    """打开高驰官方登录页；失败由调用方给出链接和重试方式。"""
    return webbrowser.open(url, new=2, autoraise=True)


def _login_page(payload):
    """只允许打开高驰官方 HTTPS 登录页，避免把用户引到伪造域名。"""
    try:
        login_url = _required_text(payload, "loginUrl")
        parsed = urllib.parse.urlsplit(login_url)
        if (parsed.scheme != "https" or not parsed.hostname
                or not (parsed.hostname == "coros.com" or parsed.hostname.endswith(".coros.com"))
                or parsed.username or parsed.password or parsed.port not in (None, 443)):
            raise McpError("高驰返回的登录页不是官方 HTTPS 地址")
        return login_url
    except ValueError:
        raise McpError("高驰返回的登录页地址无效") from None


def _poll_login_session(payload, interval):
    """等待官方登录会话确认；拿到一次性 loginTicket 后才交换授权码。"""
    _login_page(payload)
    try:
        session_id = _required_text(payload, "sessionId")
        poll_token = _required_text(payload, "pollToken")
    except McpError:
        raise McpError("高驰官方登录会话响应不完整") from None
    url = f"{LOGIN_SESSIONS_URL}/{urllib.parse.quote(session_id, safe='')}/claim"
    deadline = time.monotonic() + LOGIN_TIMEOUT
    while True:
        try:
            claim = post_json(url, None, headers={"X-Poll-Token": poll_token}, timeout=25)
        except McpError as e:
            status = getattr(e, "http_status", None)
            if status in (400, 401, 403, 404, 409, 410):
                raise McpError("高驰登录会话已失效，请重新授权") from None
            if time.monotonic() >= deadline:
                raise McpError("等待登录超时，请重新授权") from None
            time.sleep(interval)
            continue
        if not isinstance(claim, dict):
            raise McpError("高驰登录验证返回格式异常")
        status = str(claim.get("status") or "").lower()
        if status == "authorized":
            return _required_text(claim, "loginTicket")
        if status == "failed":
            raise McpError("高驰官方登录验证失败，请重新授权")
        if status in ("expired", "claimed"):
            raise McpError("登录会话已过期或已使用，请重新授权")
        if status != "pending":
            raise McpError("高驰返回了未知的登录状态，请重新授权")
        if time.monotonic() >= deadline:
            raise McpError("等待登录超时，请重新授权")
        time.sleep(interval)


def _exchange_authorization_code(authorize_url, login_ticket, client, verifier, state):
    """用登录票据完成 OAuth 授权码 + PKCE 交换；不开放任何本机回调端口。"""
    separated = urllib.parse.urlsplit(authorize_url)
    query = urllib.parse.parse_qsl(separated.query, keep_blank_values=True)
    query.append(("login_ticket", login_ticket))
    authorized_url = urllib.parse.urlunsplit(separated._replace(query=urllib.parse.urlencode(query)))
    try:
        # 官方授权的本机回调仅作为 OAuth 标识；只读 302 的 Location，绝不跟随去访问本机端口。
        response = _no_redirect_request(authorized_url)
        try:
            status = getattr(response, "status", getattr(response, "code", 0))
            if status not in (302, 303):
                raise McpError(f"高驰授权服务返回了 HTTP {status}，请重新授权")
            location = response.headers.get("Location")
            if not location:
                raise McpError("高驰授权服务没有返回授权码")
            callback = urllib.parse.urlsplit(location)
            expected = urllib.parse.urlsplit(client["redirect_uri"])
            if (callback.scheme, callback.netloc, callback.path) != (expected.scheme, expected.netloc, expected.path):
                raise McpError("高驰授权回调与注册的地址不符")
            callback_query = urllib.parse.parse_qs(callback.query)
            if callback_query.get("error"):
                raise McpError("高驰未批准本次授权，请重新授权")
            code = (callback_query.get("code") or [""])[0]
            returned_state = (callback_query.get("state") or [""])[0]
            if not code or not returned_state or not hmac.compare_digest(returned_state, state):
                raise McpError("授权码响应校验失败，请重新授权")
        finally:
            response.close()
        token = post_json(TOKEN_URL, {
            "grant_type": "authorization_code",
            "client_id": client["client_id"],
            "code": code,
            "redirect_uri": client["redirect_uri"],
            "code_verifier": verifier,
        }, form=True)
        return _token_set(token, client["client_id"])
    except urllib.error.HTTPError as e:
        raise McpError(f"高驰授权服务返回了 HTTP {e.code}，请重新授权") from None
    except (urllib.error.URLError, OSError) as e:
        raise McpError(f"高驰授权网络请求失败：{e}") from None


def register_client(redirect):
    """注册官方支持的公共 OAuth 客户端。redirect 只用于响应校验，不监听端口。"""
    try:
        with open(CLIENT_FILE, encoding="utf-8") as f:
            cli = json.load(f)
        if (isinstance(cli, dict) and cli.get("client_id") and cli.get("redirect_uri") == redirect
                and cli.get("issuer") == AUTH_BASE):
            return cli
    except (OSError, ValueError):
        pass
    cli = post_json(REGISTER_URL, {
        "redirect_uris": [redirect],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": SCOPE,
        "client_name": CLIENT_NAME,
    })
    if not isinstance(cli, dict) or not cli.get("client_id"):
        raise McpError("客户端注册失败：返回中没有 client_id")
    cli["redirect_uri"] = redirect
    cli["issuer"] = AUTH_BASE
    _write_json_atomic(CLIENT_FILE, cli, private=True)
    return cli


def run_serve(force=False):
    # --serve 是浏览器验证入口：无论本机是否有令牌，都新建官方登录会话。
    # 日常只读的 --check 才会复用并验证已有令牌；安装/重新部署不能走旧令牌捷径。
    try:
        resolve_gateway()
        cli = register_client(LOGIN_REDIRECT_URI)
        verifier, challenge = pkce_pair()
        state = base64.urlsafe_b64encode(secrets.token_bytes(24)).decode().rstrip("=")
        login = post_json(LOGIN_SESSIONS_URL, {"clientId": cli["client_id"]})
        login_url = _login_page(login)
        try:
            interval = float(login.get("intervalSeconds", 3))
        except (TypeError, ValueError):
            interval = 3.0
        interval = max(1.0, min(interval, 30.0))
        params = {
            "response_type": "code",
            "client_id": cli["client_id"],
            "redirect_uri": LOGIN_REDIRECT_URI,
            "scope": SCOPE,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": MCP_URL,
            "state": state,
        }
        authorize_url = f"{AUTH_BASE}/oauth2/authorize?{urllib.parse.urlencode(params)}"
        log("[..] 正在等待高驰官方网页登录...")
        log(f"[AUTH_URL] {login_url}")
    except (McpError, AttributeError, TypeError) as e:
        log(f"[FAIL] 无法发起官方登录：{e}")
        return 1

    if not env_flag("NO_BROWSER"):
        try:
            opened = _open_provider_browser(login_url)
            if not opened:
                log("[WARN] 未能自动打开浏览器，请手动打开上面的官方链接")
        except Exception:
            log("[WARN] 未能自动打开浏览器，请手动打开上面的官方链接")
    log(f"[..] 请在高驰官方页面完成登录并同意授权（最长 {LOGIN_TIMEOUT // 60} 分钟）...")

    try:
        login_ticket = _poll_login_session(login, interval)
        log("[VERIFY] 登录已验证，正在完成连接并读取账号与最近一次运动...")
        tok = _exchange_authorization_code(authorize_url, login_ticket, cli, verifier, state)
    except Exception as e:
        log(f"[FAIL] {e}")
        return 1
    if not isinstance(tok, dict) or not tok.get("access_token"):
        log("[FAIL] 高驰返回的令牌无效，请重新授权")
        return 1
    try:
        save_token(tok)
    except Exception as e:
        log(f"[FAIL] 令牌保存失败：{e}")
        return 1
    prof = fetch_profile(tok)
    if not prof.get("ok"):
        log(f"[FAIL] 授权已完成，但账号数据读取未通过：{prof.get('err', '未知')}")
        log("[CONNECTED] 授权完成，令牌已保存")
        return 1
    log(f"[VERIFIED] {prof['who']}" + (f" | {prof['rec']}" if prof.get("rec") else ""))
    log("[CONNECTED] 授权完成，令牌已保存")
    log("[READY] 连接完成")
    return 0


def run_check():
    tok = load_token()
    if not isinstance(tok, dict) or not tok.get("access_token"):
        log("[NO_TOKEN] 尚未连接，需要授权")
        return 1
    try:
        old_access = tok.get("access_token")
        m = Mcp(tok)
        info = m.whoami()
        if not (info or "").strip():
            raise McpError("验证返回空响应")
        if m.token_data.get("access_token") != old_access:
            log("[OK] 令牌已自动续期")
        log("[OK] 连接可用")
        log(info.strip()[:400])
        return 0
    except Exception as e:
        text = str(e)[:240]
        if isinstance(e, McpAuthError) or _is_auth_error_text(text):
            log("[EXPIRED] 令牌失效且无法自动续期，需要重新授权")
        else:
            log(f"[FAIL] 无法检查连接（不等于登录失效）：{text}")
        return 1


def run_verify():
    tok = load_token()
    if not tok:
        log("[NO_TOKEN] 尚未连接")
        return 1
    try:
        m = Mcp(tok)
        log("=== 账号 ===")
        log(m.whoami().strip()[:500])
        log("")
        log("=== 最近 1 次运动 ===")
        import datetime
        today = datetime.date.today()
        start = (today - datetime.timedelta(days=14)).strftime("%Y%m%d")
        log(m.tool("querySportRecords", {
            "startDate": start, "endDate": today.strftime("%Y%m%d"),
            "sportTypeCodes": [100, 101, 102, 103], "limit": 1,
        }).strip()[:600])
        return 0
    except Exception as e:
        log(f"[FAIL] 读取失败：{e}")
        return 1


# ---------------------------------------------------------------- 数据查询
def _ymd(offset=0):
    import datetime
    return (datetime.date.today() + datetime.timedelta(days=offset)).strftime("%Y%m%d")


def mcp(allow_write=False):
    """返回可用的 Mcp 实例；遇到认证失效会自动续期并继续原请求。"""
    tok = load_token()
    if not isinstance(tok, dict) or not tok.get("access_token"):
        log("[NO_TOKEN] 尚未连接，请先授权：python3 connect.py --serve")
        sys.exit(1)
    try:
        m = Mcp(tok, allow_write=allow_write)
        if not m.whoami().strip():
            raise McpError("验证返回空响应")
        return m
    except Exception as e:
        text = str(e)[:240]
        if isinstance(e, McpAuthError) or _is_auth_error_text(text):
            log("[EXPIRED] 令牌失效且无法自动续期，请重新授权：python3 connect.py --serve")
        else:
            log(f"[FAIL] 无法读取高驰数据：{text}")
        sys.exit(1)


def cmd_recent(days=30, limit=50):
    m = mcp()
    log(m.tool("querySportRecords", {
        "startDate": _ymd(-days), "endDate": _ymd(),
        "sportTypeCodes": [100, 101, 102, 103], "limit": limit,
    }))
    return 0


def cmd_detail(label_id, sport_type=100):
    m = mcp()
    log(m.tool("getActivityDetail", {"labelId": label_id, "sportType": sport_type}))
    return 0


def cmd_laps(label_id, sport_type=100, raw=False):
    m = mcp()
    txt = m.tool("queryActivityLapData", {"labelId": label_id, "sportType": sport_type})
    if raw:
        log(txt)
        return 0
    try:
        j = json.loads(txt)
    except Exception:
        log(txt)
        return 0

    groups = j.get("lapGroups") or []
    g = next((x for x in groups if x.get("lapDistance") == 100000), None) \
        or (groups[0] if groups else None)
    if not g:
        log(txt)
        return 0

    def pace(sec):
        try:
            sec = round(float(sec))
        except Exception:
            return "-"
        return f"{sec // 60}:{sec % 60:02d}"

    log(f"# 分段表（每圈 {g.get('lapDistance', 0) / 100000:.1f}km，共 {len(g['laps'])} 圈）")
    log("圈  距离km  配速    均心 最大心 步频 步幅m 触地ms 垂比% 功率")
    for L in g["laps"]:
        dist = L.get("distance", 0) / 100000
        log("%2d  %6.2f  %6s  %4s %5s %4s %5.2f %5s %5s %4s" % (
            L.get("lapIndex", 0), dist, pace(L.get("avgPace")),
            L.get("avgHr", "-"), L.get("maxHr", "-"), L.get("avgCadence", "-"),
            (L.get("avgStrideLength") or 0) / 100, L.get("groundTime", "-"),
            L.get("strideRatio", "-"), L.get("avgPower", "-")))
    return 0


def cmd_sleep(days=2):
    m = mcp()
    log(m.tool("querySleepOverview", {"days": days}))
    return 0


def cmd_tools():
    m = mcp()
    for t in m.list_tools():
        req = (t.get("inputSchema") or {}).get("required") or []
        tag = ""
        if t['name'] in WRITE_TOOLS:
            tag = "  [WRITE 需 --allow-write]"
        elif t['name'] in SENSITIVE_TOOLS:
            tag = "  [SENSITIVE 需 --allow-write]"
        log(f"- {t['name']}  required={req}{tag}")
    return 0


def cmd_call(name, args=None, allow_write=False):
    try:
        m = mcp(allow_write=allow_write)
        log(m.tool(name, args or {}))
    except PermissionError:
        return 2
    return 0


def cmd_context(days=14):
    """一次拉齐复盘所需的全部上下文，省去 AI 多次往返。"""
    m = mcp()
    blocks = [
        ("账号", "queryUserInfo", {}),
        ("最近运动", "querySportRecords", {
            "startDate": _ymd(-days), "endDate": _ymd(),
            "sportTypeCodes": [100, 101, 102, 103], "limit": 10}),
        ("睡眠", "querySleepOverview", {"days": 3}),
        ("睡眠HRV", "querySleepHrv", {"days": 7}),
        ("静息心率", "queryRestingHeartRate", {"days": 14}),
        ("恢复状态", "queryRecoveryStatus", {}),
        ("全天活动/交叉负荷", "queryDailyHealthData", {"days": 2}),
        ("训练负荷", "queryTrainingLoadAssessment", {"days": 42}),
        ("体能评估", "queryFitnessAssessmentOverview", {}),
    ]
    for title, name, args in blocks:
        log(f"\n===== {title} =====")
        try:
            log(m.tool(name, args).strip()[:2500])
        except Exception as e:
            log(f"[WARN] {name} 读取失败：{e}")
    return 0


# ---------------------------------------------------------------- 天气 / 档案 / 赛历 (2.3.1)
def cmd_weather(lat, lon, date=None):
    """逐小时气象（气温/湿度/露点/风）+ 热应激判定。
    2.3.1 起天气由脚本实际取数，不再依赖模型自行编造；坐标取自 --recent 的 Start Coordinates。"""
    import datetime
    if date is None:
        date = datetime.date.today().isoformat()
    url = ("https://api.open-meteo.com/v1/forecast?"
           f"latitude={lat}&longitude={lon}"
           "&hourly=temperature_2m,relative_humidity_2m,dew_point_2m,apparent_temperature,wind_speed_10m"
           f"&start_date={date}&end_date={date}&timezone=Asia%2FShanghai")
    try:
        with urllib.request.urlopen(url, timeout=25) as r:
            d = json.load(r)
    except Exception as e:
        log(f"[FAIL] 天气接口不可用：{e}")
        return 1
    if not isinstance(d, dict):
        log("[FAIL] 天气接口返回格式异常")
        return 1
    h = d.get("hourly") or {}
    if not h.get("time"):
        log("[FAIL] 天气接口未返回逐小时数据")
        return 1
    log(f"# {date} 逐小时气象（{lat}, {lon}）— 来源 api.open-meteo.com，非现场实测")
    log("时刻   气温    体感    湿度   露点    风速     热应激判定（依据 weather_adjustment.md §3）")
    for i, t in enumerate(h["time"]):
        temp, rh = h["temperature_2m"][i], h["relative_humidity_2m"][i]
        dew, app = h["dew_point_2m"][i], h["apparent_temperature"][i]
        wind = h["wind_speed_10m"][i]
        if (temp > 22 and rh > 70) or dew > 18:
            flag = "闷热潮湿档，同等配速心率代偿 +5~10 bpm"
        elif dew > 15:
            flag = "略闷，代偿 +3~6 bpm"
        else:
            flag = "舒适"
        log(f"{t[11:16]}  {temp:>5}°C {app:>6}°C {rh:>5}% {dew:>6}°C {wind:>6}km/h  {flag}")
    return 0


def load_profile():
    try:
        with open(PROFILE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def cmd_profile_show():
    p = load_profile()
    if p is None:
        log("[NO_PROFILE] 尚无个人档案。字段格式见 references/profile_schema.md；"
            "可用 --profile-set '{\"location\":{\"city\":\"深圳\"}}' 逐步建立。")
        return 1
    log(json.dumps(p, ensure_ascii=False, indent=2))
    return 0


def cmd_profile_set(payload):
    """按 JSON 合并写入本地档案；支持点路径键，如 {"goal.target_race.race_date":"2026-12-13"}。"""
    try:
        patch = json.loads(payload)
    except Exception as e:
        log(f"[FAIL] 参数不是合法 JSON：{e}")
        return 1
    if not isinstance(patch, dict):
        log("[FAIL] 参数必须是 JSON 对象")
        return 1
    p = load_profile() or {}
    for k, v in patch.items():
        if "." in k:
            cur = p
            parts = k.split(".")
            for part in parts[:-1]:
                cur = cur.setdefault(part, {})
            cur[parts[-1]] = v
        else:
            p[k] = v
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(PROFILE_FILE, "w", encoding="utf-8") as f:
        json.dump(p, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(PROFILE_FILE, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    log(f"[OK] 档案已更新：{PROFILE_FILE}")
    log(json.dumps(p, ensure_ascii=False, indent=2))
    return 0


def cmd_countdown():
    """赛历倒计时。2.3.1 起明确：本技能不内置赛事日历，日期必须由 profile.json 提供。"""
    import datetime
    p = load_profile()
    race = ((p or {}).get("goal") or {}).get("target_race") or {}
    raw = race.get("race_date")
    if not raw:
        log("[NO_RACE_DATE] 本技能不内置赛历，无法由「北马」等简称自动推出日期。"
            "请在 profile.json 填 goal.target_race.race_date（YYYY-MM-DD），"
            "例：--profile-set '{\"goal.target_race.race_date\":\"2026-12-13\"}'")
        return 1
    try:
        rd = datetime.date.fromisoformat(raw)
    except ValueError:
        log(f"[FAIL] race_date 格式错误：{raw}（应为 YYYY-MM-DD）")
        return 1
    today = datetime.date.today()
    days = (rd - today).days
    weeks = days / 7.0
    if days < 0:
        phase = "赛事已结束"
    elif weeks > 12:
        phase = "Base 基础期"
    elif weeks > 8:
        phase = "Build 提高期"
    elif weeks > 4:
        phase = "Peak 巅峰期"
    else:
        phase = "Taper 减量期"
    log(f"# 赛历倒计时 — {race.get('name') or race.get('alias') or '目标赛事'}")
    log(f"比赛日 {rd} | 今天 {today} | 剩余 {days} 天（约 {weeks:.1f} 周）| 建议阶段 {phase}")
    log("注：阶段划分为本技能经验规则（>12 / 8-12 / 4-8 / <4 周），非 Daniels / Pfitzinger 原法，"
        "请以实际周期化计划为准。")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="高驰连接与数据读取")
    ap.add_argument("--serve", action="store_true", help="启动授权流程并打印链接")
    ap.add_argument("--check", action="store_true", help="检查连接是否可用")
    ap.add_argument("--verify", action="store_true", help="打印账号与最近一次运动")
    ap.add_argument("--force", action="store_true", help="忽略已有令牌，强制重新授权")
    ap.add_argument("--context", action="store_true", help="一次拉齐复盘所需全部数据")
    ap.add_argument("--recent", type=int, nargs="?", const=30, metavar="DAYS",
                    help="最近运动记录（默认 30 天）")
    ap.add_argument("--detail", metavar="LABEL_ID", help="单次运动详情，需同时给 --sport")
    ap.add_argument("--laps", metavar="LABEL_ID", help="单次运动分段，需同时给 --sport")
    ap.add_argument("--sleep", type=int, nargs="?", const=2, metavar="DAYS",
                    help="睡眠概览（默认 2 天）")
    ap.add_argument("--sport", type=int, default=100, help="运动类型码，默认 100 跑步")
    ap.add_argument("--raw", action="store_true", help="--laps 时输出原始 JSON")
    ap.add_argument("--tools", action="store_true", help="列出全部可用工具")
    ap.add_argument("--call", nargs="+", metavar="TOOL", help="调用任意工具：--call 名称 ['{json}']")
    ap.add_argument("--allow-write", action="store_true",
                    help="放行写工具/敏感工具；必须先取得用户明确同意")
    ap.add_argument("--limit", type=int, default=50, help="--recent 返回条数上限（默认 50）")
    ap.add_argument("--weather", nargs="+", metavar="ARG",
                    help="逐小时气象：--weather 纬度 经度 [YYYY-MM-DD]")
    ap.add_argument("--profile-show", action="store_true", help="查看本地个人档案")
    ap.add_argument("--profile-set", metavar="JSON", help="按 JSON 合并写入本地个人档案")
    ap.add_argument("--countdown", action="store_true", help="读取档案比赛日计算倒计时周数")
    a = ap.parse_args()

    if a.weather:
        if len(a.weather) < 2:
            log("[FAIL] --weather 需要至少 纬度 经度 两个参数")
            sys.exit(1)
        sys.exit(cmd_weather(a.weather[0], a.weather[1],
                             a.weather[2] if len(a.weather) > 2 else None))
    if a.profile_show:
        sys.exit(cmd_profile_show())
    if a.profile_set is not None:
        sys.exit(cmd_profile_set(a.profile_set))
    if a.countdown:
        sys.exit(cmd_countdown())
    if a.context:
        sys.exit(cmd_context())
    if a.recent is not None:
        sys.exit(cmd_recent(a.recent, a.limit))
    if a.detail is not None:
        sys.exit(cmd_detail(a.detail, a.sport))
    if a.laps is not None:
        sys.exit(cmd_laps(a.laps, a.sport, a.raw))
    if a.sleep is not None:
        sys.exit(cmd_sleep(a.sleep))
    if a.tools:
        sys.exit(cmd_tools())
    if a.call:
        extra = {}
        if len(a.call) > 1:
            try:
                extra = json.loads(a.call[1])
            except Exception as e:
                log(f"[FAIL] 参数不是合法 JSON：{e}")
                sys.exit(1)
        sys.exit(cmd_call(a.call[0], extra, a.allow_write))
    if a.check:
        sys.exit(run_check())
    if a.verify:
        sys.exit(run_verify())
    sys.exit(run_serve(a.force))
