import os
import logging
from datetime import timedelta
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt

from ai_prompts.ai_dash_menu_engine import generate_prompt as dash_menu_ai_prompt
from api.deps import FiniteModel, enforce_login_lockout, limiter, record_password_attempt, refuse_writes_during_restore, require_step_up, _error_500
from config import BASE_DIR, load_config, update_config_atomic, validate_mcp_reports_per_hour, validate_mcp_research_limits, validate_mcp_talk_messages_per_hour, validate_mcp_write_limits
from constants import DATA_SOURCE_API_KEY_ENV, DATA_SOURCE_API_KEY_MAX_CHARS, INVESTMENT_POLICY_MAX_CHARS, MCP_DASH_MENU_TEXT_MAX_CHARS, MCP_KEYS_MAX, MCP_KEY_NAME_MAX_CHARS, MCP_PROBLEM_RESOLUTION_MAX_CHARS, MCP_PROBLEM_ROWS, YAHOO_COOKIE_ENV, YAHOO_COOKIE_MAX_CHARS
from data_sources import lsedata, yahoo_account
from data_sources.gate import BreakerOpenError, GateBusyError
from db import mcp_write_log
from db.database import get_connection
from mcp_server import audit, dash_menu, keys as mcp_keys, problems as mcp_problems, writes as mcp_writes
from mcp_server.auth import lan_enabled
from mcp_server.resources import investment_policy
from utils import clean_display_text, write_text_atomic

logger = logging.getLogger(__name__)

auth_router = APIRouter()


def _smtp_send(smtp_host, smtp_port, smtp_user, smtp_pass, smtp_from, recipients, msg):
    import smtplib
    if smtp_port == 465:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10) as s:
            s.ehlo()
            if smtp_user and smtp_pass:
                s.login(smtp_user, smtp_pass)
            s.sendmail(smtp_from, recipients, msg.as_string())
    elif smtp_port == 25:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as s:
            s.ehlo()
            if smtp_user and smtp_pass:
                s.login(smtp_user, smtp_pass)
            s.sendmail(smtp_from, recipients, msg.as_string())
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as s:
            s.ehlo()
            s.starttls()
            if smtp_user and smtp_pass:
                s.login(smtp_user, smtp_pass)
            s.sendmail(smtp_from, recipients, msg.as_string())


class LoginRequest(BaseModel):
    username: str
    password: str
    remember_me: bool = False


@auth_router.post("/login")
@limiter.limit("10/minute")
def login(request: Request, body: LoginRequest, response: Response):
    import secrets as _secrets
    from auth import check_dashboard_password, create_session_token, cookie_kwargs
    enforce_login_lockout()
    valid_user = _secrets.compare_digest(
        body.username.encode(), os.environ.get("DASHBOARD_USERNAME", "").encode()
    )
    valid_pass = check_dashboard_password(body.password)
    record_password_attempt(request, "login", valid_user and valid_pass, known_user=valid_user)
    if not (valid_user and valid_pass):
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    remember = True if body.remember_me else False
    token = create_session_token(os.environ.get("DASHBOARD_USERNAME", ""), remember)
    response.set_cookie(value=token, **cookie_kwargs(remember))
    return {"status": "ok"}


class StepUpRequest(BaseModel):
    password: str


@auth_router.post("/step-up")
@limiter.limit("5/minute")
def step_up(request: Request, body: StepUpRequest, response: Response):
    from auth import (
        COOKIE_NAME, STEP_UP_MAX_AGE, check_dashboard_password, create_step_up_token,
        step_up_cookie_kwargs, verify_session_token,
    )
    session = request.cookies.get(COOKIE_NAME, "")
    if not session or not verify_session_token(session):
        raise HTTPException(status_code=401, detail="A signed-in session is required.")
    enforce_login_lockout()
    password_ok = check_dashboard_password(body.password)
    record_password_attempt(request, "step-up", password_ok)
    if not password_ok:
        raise HTTPException(status_code=401, detail="Incorrect password.")
    response.set_cookie(value=create_step_up_token(session), **step_up_cookie_kwargs())
    return {"status": "ok", "expires_in": STEP_UP_MAX_AGE}


def _secret_update(value: str, clear: bool) -> Optional[str]:
    if clear:
        return ""
    return value if value.strip() else None


def _generate_env_secret(name: str) -> str:
    import secrets as _secrets
    from dotenv import set_key
    value = _secrets.token_hex(32)
    set_key(str(BASE_DIR / ".env"), name, value)
    os.environ[name] = value
    return value


@auth_router.post("/generate-api-key", dependencies=[Depends(require_step_up)])
def generate_api_key():
    return {"api_key": _generate_env_secret("API_KEY")}


@auth_router.post("/generate-embed-token", dependencies=[Depends(require_step_up)])
def generate_embed_token():
    return {"embed_token": _generate_env_secret("EMBED_TOKEN")}


class McpKeyBody(BaseModel):
    name: str = Field(min_length=1, max_length=MCP_KEY_NAME_MAX_CHARS)


@auth_router.get("/mcp-keys")
def list_mcp_keys():
    return {"status": "success", "keys": mcp_keys.list_keys(), "writes_enabled": bool(load_config().get("MCP_WRITES_ENABLED"))}


def _require_mcp_lan_enabled() -> None:
    if not lan_enabled():
        raise HTTPException(status_code=409, detail="Turn on Local/LAN Access first.")


@auth_router.post("/mcp-keys", dependencies=[Depends(require_step_up)])
@limiter.limit("10/minute")
def create_mcp_key(request: Request, body: McpKeyBody):
    _require_mcp_lan_enabled()
    name = clean_display_text(body.name, MCP_KEY_NAME_MAX_CHARS)
    if not name:
        raise HTTPException(status_code=400, detail="Enter a name for the key.")
    try:
        created = mcp_keys.create_key(name)
    except mcp_keys.KeyLimitReached:
        raise HTTPException(status_code=409, detail=f"At most {MCP_KEYS_MAX} MCP keys can exist. Delete one first.")
    except mcp_keys.DuplicateKeyName:
        raise HTTPException(status_code=409, detail="A key with that name already exists.")
    return {"status": "success", **created}


@auth_router.post("/mcp-keys/{key_id}/name", dependencies=[Depends(require_step_up)])
@limiter.limit("20/minute")
def rename_mcp_key(request: Request, key_id: int, body: McpKeyBody):
    name = clean_display_text(body.name, MCP_KEY_NAME_MAX_CHARS)
    if not name:
        raise HTTPException(status_code=400, detail="Enter a name for the key.")
    try:
        renamed = mcp_keys.rename_key(key_id, name)
    except mcp_keys.DuplicateKeyName:
        raise HTTPException(status_code=409, detail="A key with that name already exists.")
    if not renamed:
        raise HTTPException(status_code=404, detail="No such MCP key.")
    audit.record_action(f"rename: key #{key_id}", request.client.host if request.client else None)
    return {"status": "success", "name": name}


@auth_router.delete("/mcp-keys/{key_id}", dependencies=[Depends(require_step_up)])
@limiter.limit("20/minute")
def delete_mcp_key(request: Request, key_id: int):
    _require_mcp_lan_enabled()
    if not mcp_keys.delete_key(key_id):
        raise HTTPException(status_code=404, detail="No such MCP key.")
    return {"status": "success"}


class McpLanToggle(BaseModel):
    enabled: bool


@auth_router.post("/mcp-lan/enabled")
@limiter.limit("10/minute")
def set_mcp_lan_enabled(request: Request, body: McpLanToggle):
    if body.enabled:
        require_step_up(request)
    update_config_atomic({"MCP_LAN_ENABLED": body.enabled})
    return {"status": "success", "enabled": body.enabled}


@auth_router.post("/mcp-writes/enabled")
@limiter.limit("10/minute")
def set_mcp_writes_enabled(request: Request, body: McpLanToggle):
    if body.enabled:
        require_step_up(request)
    update_config_atomic({"MCP_WRITES_ENABLED": body.enabled})
    return {"status": "success", "enabled": body.enabled}


@auth_router.post("/mcp-dip-radar/enabled")
@limiter.limit("10/minute")
def set_mcp_dip_radar_enabled(request: Request, body: McpLanToggle):
    if body.enabled:
        require_step_up(request)
    update_config_atomic({"MCP_DIP_RADAR_ENABLED": body.enabled})
    return {"status": "success", "enabled": body.enabled}


class McpWriteLimits(BaseModel):
    changes_per_day: StrictInt
    adds_per_day: StrictInt
    dip_radar_monitors: StrictInt
    dip_radar_days: StrictInt


@auth_router.post("/mcp-writes/limits")
@limiter.limit("10/minute")
def set_mcp_write_limits(request: Request, body: McpWriteLimits):
    try:
        limits = validate_mcp_write_limits(body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    current = load_config()["MCP_WRITE_LIMITS"]
    if any(limits[key] > current[key] for key in limits):
        require_step_up(request)
    update_config_atomic({"MCP_WRITE_LIMITS": limits})
    audit.record_action("write-limits changed", request.client.host if request.client else None)
    return {"status": "success", "limits": limits}


@auth_router.get("/mcp-writes/changes")
@limiter.limit("60/minute")
def get_mcp_write_changes(
    request: Request,
    status: list[str] = Query(default=[], max_length=len(mcp_writes.SHOWN_STATUSES)),
    kind: Optional[str] = Query(default=None, max_length=16),
    connection: Optional[str] = Query(default=None, max_length=32, pattern=r"^(key|oauth|dashboard):\d{1,9}$"),
):
    if any(s not in mcp_writes.SHOWN_STATUSES for s in status) or (kind is not None and kind not in mcp_writes.KIND_GROUPS):
        raise HTTPException(status_code=400, detail="Unknown status or change type.")
    try:
        return {"status": "success", **mcp_writes.recent_changes(status, kind, connection)}
    except Exception as e:
        logger.error("get_mcp_write_changes failed: %s", e)
        return _error_500(e)


@auth_router.get("/mcp-problems")
@limiter.limit("60/minute")
def get_mcp_problems(
    request: Request,
    kind: list[str] = Query(default=[], max_length=len(mcp_problems.KINDS)),
    tool: Optional[str] = Query(default=None, max_length=64),
    connection: Optional[str] = Query(default=None, max_length=32, pattern=r"^(key|oauth):\d{1,9}$"),
    limit: int = Query(default=MCP_PROBLEM_ROWS, ge=1, le=MCP_PROBLEM_ROWS),
    status: list[str] = Query(default=[], max_length=len(mcp_problems.STATUSES)),
):
    if (any(k not in mcp_problems.KINDS for k in kind) or any(s not in mcp_problems.STATUSES for s in status)
            or (tool is not None and tool not in mcp_problems.registered_tools())):
        raise HTTPException(status_code=400, detail="Unknown problem type, status or tool.")
    try:
        return {"status": "success", **mcp_problems.recent_problems(kind, tool, connection, limit, status), "reports_per_hour": load_config()["MCP_REPORTS_PER_HOUR"]}
    except Exception as e:
        logger.error("get_mcp_problems failed: %s", e)
        return _error_500(e)


class McpProblemStatus(BaseModel):
    status: str = Field(max_length=16)
    resolution: Optional[str] = Field(default=None, max_length=MCP_PROBLEM_RESOLUTION_MAX_CHARS)


@auth_router.post("/mcp-problems/{problem_id}/status")
@limiter.limit("30/minute")
def set_mcp_problem_status(request: Request, body: McpProblemStatus, problem_id: int = Path(ge=1, le=2**31 - 1)):
    if body.status not in mcp_problems.STATUSES:
        raise HTTPException(status_code=400, detail="Unknown status.")
    if not mcp_problems.set_status(problem_id, body.status, body.resolution):
        raise HTTPException(status_code=404, detail="Unknown problem.")
    return {"status": "success"}


class McpProblemDismiss(BaseModel):
    ids: list[Annotated[StrictInt, Field(ge=1, le=2**31 - 1)]] = Field(min_length=1, max_length=MCP_PROBLEM_ROWS)
    resolution: Optional[str] = Field(default=None, max_length=MCP_PROBLEM_RESOLUTION_MAX_CHARS)


@auth_router.post("/mcp-problems/dismiss")
@limiter.limit("30/minute")
def dismiss_mcp_problems(request: Request, body: McpProblemDismiss):
    return {"status": "success", "dismissed": mcp_problems.dismiss_open(body.ids, body.resolution)}


class McpReportLimit(BaseModel):
    reports_per_hour: StrictInt


@auth_router.post("/mcp-problems/report-limit")
@limiter.limit("10/minute")
def set_mcp_report_limit(request: Request, body: McpReportLimit):
    try:
        value = validate_mcp_reports_per_hour(body.reports_per_hour)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if value > load_config()["MCP_REPORTS_PER_HOUR"]:
        require_step_up(request)
    update_config_atomic({"MCP_REPORTS_PER_HOUR": value})
    audit.record_action("report limit changed", request.client.host if request.client else None)
    return {"status": "success", "reports_per_hour": value}


@auth_router.post("/mcp-writes/changes/{change_id}/undo", dependencies=[Depends(refuse_writes_during_restore)])
@limiter.limit("20/minute")
def undo_mcp_write_change(request: Request, change_id: str):
    if len(change_id) > 32:
        raise HTTPException(status_code=404, detail="No such change that can be undone.")
    try:
        result = mcp_writes.undo_from_dashboard(change_id)
    except mcp_writes.UndoRefused as refusal:
        return JSONResponse(status_code=409, content={"status": "error", "message": refusal.text})
    except Exception as e:
        logger.error("undo_mcp_write_change failed: %s", e)
        return _error_500(e)
    audit.record_action(f"change undone: {result['change_id']}", request.client.host if request.client else None)
    return {"status": "success", **result}


@auth_router.post("/mcp-talk/enabled")
@limiter.limit("10/minute")
def set_mcp_talk_enabled(request: Request, body: McpLanToggle):
    if body.enabled:
        require_step_up(request)
    update_config_atomic({"MCP_TALK_ENABLED": body.enabled})
    return {"status": "success", "enabled": body.enabled}


class McpTalkLimit(BaseModel):
    messages_per_hour: StrictInt


@auth_router.post("/mcp-talk/limit")
@limiter.limit("10/minute")
def set_mcp_talk_limit(request: Request, body: McpTalkLimit):
    try:
        value = validate_mcp_talk_messages_per_hour(body.messages_per_hour)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if value > load_config()["MCP_TALK_MESSAGES_PER_HOUR"]:
        require_step_up(request)
    update_config_atomic({"MCP_TALK_MESSAGES_PER_HOUR": value})
    audit.record_action("talk limit changed", request.client.host if request.client else None)
    return {"status": "success", "messages_per_hour": value}


@auth_router.post("/mcp-keys/{key_id}/talk")
@limiter.limit("20/minute")
def set_mcp_key_talk(request: Request, key_id: int, body: McpLanToggle):
    if body.enabled:
        require_step_up(request)
    if not mcp_keys.set_talk_allowed(key_id, body.enabled):
        raise HTTPException(status_code=404, detail="No such MCP key.")
    audit.record_action(f"talk-{'on' if body.enabled else 'off'}: key #{key_id}", request.client.host if request.client else None)
    return {"status": "success", "enabled": body.enabled}


@auth_router.post("/mcp-research/enabled")
@limiter.limit("10/minute")
def set_mcp_research_enabled(request: Request, body: McpLanToggle):
    if body.enabled:
        require_step_up(request)
    update_config_atomic({"MCP_RESEARCH_ENABLED": body.enabled})
    return {"status": "success", "enabled": body.enabled}


class McpResearchLimits(BaseModel):
    tickers_per_call: StrictInt
    tickers_per_hour: StrictInt
    tickers_per_day: StrictInt


@auth_router.post("/mcp-research/limits")
@limiter.limit("10/minute")
def set_mcp_research_limits(request: Request, body: McpResearchLimits):
    try:
        research_limits = validate_mcp_research_limits(body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    current = load_config()["MCP_RESEARCH_LIMITS"]
    if any(research_limits[key] > current[key] for key in research_limits):
        require_step_up(request)
    update_config_atomic({"MCP_RESEARCH_LIMITS": research_limits})
    audit.record_action("research-limits changed", request.client.host if request.client else None)
    return {"status": "success", "limits": research_limits}


@auth_router.get("/mcp-research/usage")
@limiter.limit("60/minute")
def get_mcp_research_usage(request: Request):
    now = mcp_writes._now()
    return {
        "status": "success",
        "today": mcp_write_log.research_count(mcp_writes._day_start(now)),
        "last_hour": mcp_write_log.research_count(mcp_writes._stamp(now - timedelta(hours=1))),
    }


@auth_router.post("/mcp-keys/{key_id}/research")
@limiter.limit("20/minute")
def set_mcp_key_research(request: Request, key_id: int, body: McpLanToggle):
    if body.enabled:
        require_step_up(request)
    if not mcp_keys.set_research_allowed(key_id, body.enabled):
        raise HTTPException(status_code=404, detail="No such MCP key.")
    audit.record_action(f"research-{'on' if body.enabled else 'off'}: key #{key_id}", request.client.host if request.client else None)
    return {"status": "success", "enabled": body.enabled}


@auth_router.post("/mcp-keys/{key_id}/writes")
@limiter.limit("20/minute")
def set_mcp_key_writes(request: Request, key_id: int, body: McpLanToggle):
    if body.enabled:
        require_step_up(request)
    if not mcp_keys.set_write_allowed(key_id, body.enabled):
        raise HTTPException(status_code=404, detail="No such MCP key.")
    audit.record_action(f"writes-{'on' if body.enabled else 'off'}: key #{key_id}", request.client.host if request.client else None)
    return {"status": "success", "enabled": body.enabled}


class DashMenuBody(BaseModel):
    text: str = Field(max_length=MCP_DASH_MENU_TEXT_MAX_CHARS)


@auth_router.get("/mcp-dash-menu")
@limiter.limit("60/minute")
def get_dash_menu(request: Request):
    catalogue = dash_menu.playbooks()
    return {
        "status": "success",
        "text": dash_menu.menu_text(dash_menu.stored_menu()),
        "playbooks": [{"name": name, "kind": entry["kind"], "title": entry["title"]} for name, entry in sorted(catalogue.items())],
    }


@auth_router.post("/mcp-dash-menu")
@limiter.limit("10/minute")
def save_dash_menu(request: Request, body: DashMenuBody):
    try:
        entries = dash_menu.parse_menu(body.text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    update_config_atomic({"MCP_DASH_MENU": entries})
    audit.record_action("dash-menu changed", request.client.host if request.client else None)
    return {"status": "success", "text": dash_menu.menu_text(entries)}


@auth_router.get("/mcp-dash-menu/ai-prompt")
@limiter.limit("20/minute")
def get_dash_menu_ai_prompt(request: Request):
    return {"status": "success", "prompt": dash_menu_ai_prompt()}


@auth_router.get("/investment-policy")
def get_investment_policy():
    text, load_error = investment_policy.load_policy_file()
    configured = text is not None
    return {
        "status": "success",
        "configured": configured,
        "text": text if configured else investment_policy.policy_template(),
        "load_error": load_error,
        "max_chars": INVESTMENT_POLICY_MAX_CHARS,
    }


class InvestmentPolicyBody(FiniteModel):
    text: str = Field(max_length=INVESTMENT_POLICY_MAX_CHARS)


@auth_router.put("/investment-policy")
@limiter.limit("10/minute")
def save_investment_policy(request: Request, body: InvestmentPolicyBody):
    try:
        write_text_atomic(investment_policy.POLICY_PATH, body.text)
    except UnicodeEncodeError:
        raise HTTPException(status_code=422, detail="The policy text contains characters that cannot be saved.")
    except OSError as e:
        return _error_500(e)
    logger.info("Investment policy saved (%d characters)", len(body.text))
    return {"status": "success", "configured": bool(body.text.strip()), "length": len(body.text)}


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str
    confirm_password: str


def _store_new_password(new_password: str) -> None:
    from dotenv import set_key
    from auth import bump_session_epoch, clear_login_failures, hash_password

    new_hash = hash_password(new_password)
    env_path = str(BASE_DIR / ".env")
    set_key(env_path, "DASHBOARD_PASSWORD_HASH", new_hash)
    set_key(env_path, "DASHBOARD_PASSWORD", "")
    os.environ["DASHBOARD_PASSWORD_HASH"] = new_hash
    os.environ["DASHBOARD_PASSWORD"] = ""
    bump_session_epoch()
    clear_login_failures()


def _check_new_password(new_password: str, confirm_password: str) -> None:
    from auth import password_policy_error

    if new_password != confirm_password:
        raise HTTPException(status_code=400, detail="Passwords do not match.")
    policy_error = password_policy_error(new_password)
    if policy_error:
        raise HTTPException(status_code=400, detail=policy_error)


@auth_router.post("/change-password")
@limiter.limit("5/minute")
def change_password(request: Request, body: ChangePasswordRequest, response: Response):
    from auth import COOKIE_NAME, check_dashboard_password, cookie_kwargs, create_session_token, session_claims

    enforce_login_lockout()
    current_ok = check_dashboard_password(body.current_password)
    record_password_attempt(request, "change-password", current_ok)
    if not current_ok:
        raise HTTPException(status_code=400, detail="Current password is incorrect.")
    _check_new_password(body.new_password, body.confirm_password)

    claims = session_claims(request.cookies.get(COOKIE_NAME, ""))
    _store_new_password(body.new_password)
    if claims:
        remember = claims.get("r") is True
        token = create_session_token(os.environ.get("DASHBOARD_USERNAME", ""), remember)
        response.set_cookie(value=token, **cookie_kwargs(remember))
    return {"status": "ok"}


class PasswordResetRequestBody(BaseModel):
    email: str


class PasswordResetBody(BaseModel):
    token: str
    new_password: str
    confirm_password: str


def _send_reset_notification(reset_url: str) -> bool:
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart

    smtp_host = os.environ.get("SMTP_HOST", "")
    account_email = os.environ.get("ACCOUNT_EMAIL", "")
    if smtp_host and account_email:
        smtp_port = int(os.environ.get("SMTP_PORT", "587"))
        smtp_user = os.environ.get("SMTP_USER", "")
        smtp_pass = os.environ.get("SMTP_PASS", "")
        smtp_from = os.environ.get("SMTP_FROM", smtp_user) or "noreply@quantamental"
        body_text = (
            f"Click the link below to reset your Quantamental password.\n"
            f"This link expires in 1 hour.\n\n{reset_url}\n\n"
            f"If you did not request a reset, ignore this message."
        )
        msg = MIMEMultipart("alternative")
        msg["Subject"] = "Quantamental — Password Reset"
        msg["From"] = smtp_from
        msg["To"] = account_email
        msg.attach(MIMEText(body_text, "plain"))
        try:
            _smtp_send(smtp_host, smtp_port, smtp_user, smtp_pass, smtp_from, [account_email], msg)
            logger.info("Password reset email sent to %s", account_email)
            return True
        except Exception as e:
            logger.warning("SMTP send failed: %s", e)

    if os.environ.get("NEXTCLOUD_URL"):
        from notifications.nextcloud_talk import send_text_message
        if send_text_message(f"Password reset link (expires 1h):\n{reset_url}", {}):
            logger.info("Password reset link sent via Nextcloud Talk")
            return True
        logger.warning("Nextcloud reset notification failed")

    return False


_RESET_REQUEST_REPLY = {"status": "ok", "message": "If the email matches, a reset link has been sent."}


def _issue_reset_link(email: str) -> None:
    import secrets
    import hashlib as _hl
    from datetime import datetime, timezone, timedelta

    account_email = os.environ.get("ACCOUNT_EMAIL", "")
    if not account_email or email.lower().strip() != account_email.lower().strip():
        return

    token = secrets.token_urlsafe(32)
    token_hash = _hl.sha256(token.encode()).hexdigest()
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")

    conn = None
    try:
        conn = get_connection()
        conn.execute("UPDATE password_reset_tokens SET used = 1 WHERE used = 0")
        conn.execute(
            "INSERT INTO password_reset_tokens (token_hash, expires_at, used) VALUES (?, ?, 0)",
            (token_hash, expires_at),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()

    server_url = load_config().get("SERVER_URL", "http://localhost")
    port = load_config().get("PORT", 8090)
    base = server_url.rstrip("/")
    if not (base.endswith(":8090") or base.endswith(f":{port}")):
        base = f"{base}:{port}"

    if not _send_reset_notification(f"{base}/reset-password?token={token}"):
        logger.warning("Password reset link could not be delivered: no working SMTP or Nextcloud Talk channel")


@auth_router.post("/request-password-reset")
@limiter.limit("3/hour")
def request_password_reset(request: Request, body: PasswordResetRequestBody, background_tasks: BackgroundTasks):
    background_tasks.add_task(_issue_reset_link, body.email)
    return _RESET_REQUEST_REPLY


@auth_router.post("/reset-password")
@limiter.limit("10/hour")
def reset_password(request: Request, body: PasswordResetBody):
    import hashlib as _hl
    from datetime import datetime, timezone

    _check_new_password(body.new_password, body.confirm_password)

    token_hash = _hl.sha256(body.token.encode()).hexdigest()
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT expires_at, used FROM password_reset_tokens WHERE token_hash = ?",
            (token_hash,),
        ).fetchone()
        if not row or row["used"] or row["expires_at"] < now_utc:
            raise HTTPException(status_code=400, detail="Reset link is invalid or has expired.")
        conn.execute(
            "UPDATE password_reset_tokens SET used = 1 WHERE token_hash = ?",
            (token_hash,),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()

    _store_new_password(body.new_password)
    return {"status": "ok"}


class SaveAccountEmailRequest(BaseModel):
    email: str


@auth_router.post("/save-account-email", dependencies=[Depends(require_step_up)])
def save_account_email(body: SaveAccountEmailRequest):
    from dotenv import set_key
    set_key(str(BASE_DIR / ".env"), "ACCOUNT_EMAIL", body.email.strip())
    os.environ["ACCOUNT_EMAIL"] = body.email.strip()
    return {"status": "ok"}


class SaveNextcloudSettingsRequest(BaseModel):
    NEXTCLOUD_URL: str
    BOT_USERNAME: str
    APP_PASSWORD: str = ""
    CONVERSATION_TOKEN: str = ""
    CLEAR_APP_PASSWORD: bool = False
    CLEAR_CONVERSATION_TOKEN: bool = False
    MCP_BOT_USERNAME: str = ""
    MCP_APP_PASSWORD: str = ""
    MCP_CONVERSATION_TOKEN: str = ""
    CLEAR_MCP_APP_PASSWORD: bool = False
    CLEAR_MCP_CONVERSATION_TOKEN: bool = False


@auth_router.post("/save-nextcloud-settings", dependencies=[Depends(require_step_up)])
def save_nextcloud_settings(body: SaveNextcloudSettingsRequest):
    from dotenv import set_key
    env_path = str(BASE_DIR / ".env")
    mapping = {
        "NEXTCLOUD_URL": body.NEXTCLOUD_URL,
        "NEXTCLOUD_BOT_USERNAME": body.BOT_USERNAME,
        "NEXTCLOUD_APP_PASSWORD": _secret_update(body.APP_PASSWORD, body.CLEAR_APP_PASSWORD),
        "NEXTCLOUD_CONVERSATION_TOKEN": _secret_update(body.CONVERSATION_TOKEN, body.CLEAR_CONVERSATION_TOKEN),
        "NEXTCLOUD_MCP_BOT_USERNAME": body.MCP_BOT_USERNAME,
        "NEXTCLOUD_MCP_APP_PASSWORD": _secret_update(body.MCP_APP_PASSWORD, body.CLEAR_MCP_APP_PASSWORD),
        "NEXTCLOUD_MCP_CONVERSATION_TOKEN": _secret_update(body.MCP_CONVERSATION_TOKEN, body.CLEAR_MCP_CONVERSATION_TOKEN),
    }
    for key, value in mapping.items():
        if value is None:
            continue
        set_key(env_path, key, value)
        os.environ[key] = value
    return {"status": "ok"}


class TestNextcloudMessageRequest(BaseModel):
    __test__ = False
    sender: Literal["notification", "mcp"] = "notification"


@auth_router.post("/test-nextcloud-message", dependencies=[Depends(require_step_up)])
def test_nextcloud_message(body: Optional[TestNextcloudMessageRequest] = None):
    from notifications import nextcloud_talk
    from notifications.notification_engine import send_test_message
    sender = body.sender if body else nextcloud_talk.NOTIFICATION_SENDER
    missing = nextcloud_talk.credentials_missing(sender)
    if missing:
        return JSONResponse(status_code=400, content={"status": "error", "message": f"Missing credentials: {', '.join(missing)}"})
    ok = send_test_message(sender)
    if ok:
        if sender == nextcloud_talk.MCP_SENDER:
            message = "MCP bot test message sent successfully."
            if not nextcloud_talk.mcp_bot_pair_set():
                message += " (sent as the notification bot: no MCP bot set)"
        else:
            message = "Test message sent successfully."
        return JSONResponse(content={"status": "success", "message": message})
    return JSONResponse(status_code=500, content={"status": "error", "message": "Send failed. Check server logs for the HTTP error detail."})


class SaveGhostfolioSettingsRequest(BaseModel):
    GHOSTFOLIO_URL: str
    GHOSTFOLIO_TOKEN: str = ""
    CLEAR_GHOSTFOLIO_TOKEN: bool = False


@auth_router.post("/save-ghostfolio-settings", dependencies=[Depends(require_step_up)])
def save_ghostfolio_settings(body: SaveGhostfolioSettingsRequest):
    from dotenv import set_key
    env_path = str(BASE_DIR / ".env")
    set_key(env_path, "GHOSTFOLIO_URL", body.GHOSTFOLIO_URL)
    os.environ["GHOSTFOLIO_URL"] = body.GHOSTFOLIO_URL
    token = _secret_update(body.GHOSTFOLIO_TOKEN, body.CLEAR_GHOSTFOLIO_TOKEN)
    if token is not None:
        set_key(env_path, "GHOSTFOLIO_TOKEN", token)
        os.environ["GHOSTFOLIO_TOKEN"] = token
    return {"status": "ok"}


class SaveFredApiKeyRequest(BaseModel):
    FRED_API_KEY: str = ""
    CLEAR_FRED_API_KEY: bool = False


@auth_router.post("/save-fred-api-key", dependencies=[Depends(require_step_up)])
def save_fred_api_key(body: SaveFredApiKeyRequest):
    from dotenv import set_key
    env_path = str(BASE_DIR / ".env")
    key = _secret_update(body.FRED_API_KEY, body.CLEAR_FRED_API_KEY)
    if key is not None:
        set_key(env_path, "FRED_API_KEY", key)
        os.environ["FRED_API_KEY"] = key
    return {"status": "ok"}


DataSourceId = Annotated[str, Path(pattern=r"^[a-z]{1,20}$")]


class DataSourceApiKeyRequest(BaseModel):
    api_key: str = Field(default="", max_length=DATA_SOURCE_API_KEY_MAX_CHARS, pattern=r"^[\x21-\x7e]*$")
    clear: bool = False


def _data_source_key_env(source: str) -> str:
    """The .env name of a source that takes a key; any other path value is refused, so a request never picks the variable written."""
    env_name = DATA_SOURCE_API_KEY_ENV.get(source)
    if env_name is None:
        raise HTTPException(status_code=404, detail="Unknown data source.")
    return env_name


_DATA_SOURCE_KEY_TESTS = {lsedata.SOURCE: lambda: lsedata.request("usage", {}, dataset="usage")}


@auth_router.post("/data-sources/{source}/api-key", dependencies=[Depends(require_step_up)])
@limiter.limit("10/minute")
def save_data_source_api_key(request: Request, source: DataSourceId, body: DataSourceApiKeyRequest):
    from dotenv import set_key
    env_name = _data_source_key_env(source)
    key = _secret_update(body.api_key, body.clear)
    if key is not None:
        set_key(str(BASE_DIR / ".env"), env_name, key)
        os.environ[env_name] = key
        if source == lsedata.SOURCE:
            lsedata.clear_auth_refusal()
    return {"status": "ok", "message": "API key cleared." if body.clear else ("API key saved." if key else "API key unchanged.")}


@auth_router.post("/data-sources/{source}/test-key", dependencies=[Depends(require_step_up)])
@limiter.limit("5/minute")
def test_data_source_api_key(request: Request, source: DataSourceId):
    _data_source_key_env(source)
    try:
        _DATA_SOURCE_KEY_TESTS[source]()
    except (lsedata.LseDataError, BreakerOpenError, GateBusyError) as e:
        logger.warning("Data source key test for %s failed: %s", source, e)
        raise HTTPException(status_code=400, detail="The key could not be confirmed. See the server log for details.")
    return {"status": "ok", "message": "The key works."}


class YahooSignInRequest(BaseModel):
    cookie_t: str = Field(default="", max_length=YAHOO_COOKIE_MAX_CHARS, pattern=r"^[\x21-\x3a\x3c-\x7e]*$")
    cookie_y: str = Field(default="", max_length=YAHOO_COOKIE_MAX_CHARS, pattern=r"^[\x21-\x3a\x3c-\x7e]*$")
    clear: bool = False


@auth_router.post("/data-sources/yahoo-sign-in", dependencies=[Depends(require_step_up)])
@limiter.limit("10/minute")
def save_yahoo_sign_in(request: Request, body: YahooSignInRequest):
    """Both cookies belong to one sign-in, so one alone is refused."""
    from dotenv import set_key
    if bool(body.cookie_t) != bool(body.cookie_y):
        raise HTTPException(status_code=400, detail="Enter both cookies, T and Y, from the same sign-in.")
    if not body.clear and not body.cookie_t:
        return {"status": "ok", "message": "Sign-in unchanged."}
    for name, value in (("T", body.cookie_t), ("Y", body.cookie_y)):
        value = "" if body.clear else value
        set_key(str(BASE_DIR / ".env"), YAHOO_COOKIE_ENV[name], value)
        os.environ[YAHOO_COOKIE_ENV[name]] = value
    yahoo_account.cookies_changed()
    return {"status": "ok", "message": "Sign-in cleared." if body.clear else "Sign-in saved."}


@auth_router.post("/data-sources/yahoo-sign-in/test", dependencies=[Depends(require_step_up)])
@limiter.limit("5/minute")
def test_yahoo_sign_in(request: Request):
    problem = yahoo_account.unavailable(even_when_off=True)
    if problem not in (None, "sign-in expired"):
        raise HTTPException(status_code=400, detail=f"The sign-in cannot be tested: {problem}.")
    try:
        works = yahoo_account.signed_in_chart_has_bars()
    except Exception as e:
        logger.warning("The Yahoo sign-in test failed: %s", type(e).__name__)
        raise HTTPException(status_code=400, detail="Yahoo could not be asked. Try again in a few minutes; see the server log for details.")
    if not works:
        raise HTTPException(status_code=400, detail="Yahoo answers as if signed out. Copy both cookies again from a browser that is signed in to Yahoo.")
    if problem == "sign-in expired":
        yahoo_account.cookies_changed()
    return {"status": "ok", "message": "The sign-in works." + (" Switch it on above to use it." if yahoo_account.unavailable() == "disabled" else "")}


class SaveHFTokenRequest(BaseModel):
    HF_TOKEN: str = ""
    CLEAR_HF_TOKEN: bool = False


@auth_router.post("/save-hf-token", dependencies=[Depends(require_step_up)])
def save_hf_token(body: SaveHFTokenRequest):
    from dotenv import set_key
    env_path = str(BASE_DIR / ".env")
    token = _secret_update(body.HF_TOKEN, body.CLEAR_HF_TOKEN)
    if token is not None:
        set_key(env_path, "HF_TOKEN", token)
        os.environ["HF_TOKEN"] = token
    return {"status": "ok", "message": "HF Token saved."}


class TestHFTokenRequest(BaseModel):
    HF_TOKEN: str = ""


@auth_router.post("/test-hf-token", dependencies=[Depends(require_step_up)])
def test_hf_token(body: TestHFTokenRequest):
    token = body.HF_TOKEN.strip() or os.environ.get("HF_TOKEN", "")
    if not token:
        raise HTTPException(status_code=400, detail="No HuggingFace token provided. Enter a token and try again.")
    try:
        import requests
        from data_sources.providers import watch
        with watch("huggingface", "token_test") as call:
            resp = requests.get(
                "https://huggingface.co/api/whoami-v2",
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            )
            try:
                resp.raise_for_status()
            except requests.HTTPError as e:
                call.answered(e, 401, 403)
                raise
            info = resp.json()
        username = info.get("name") or info.get("fullname") or "unknown"
        return {"status": "ok", "message": f"Token is valid. Authenticated as: {username}"}
    except Exception as e:
        logger.warning("HuggingFace token test failed: %s", e)
        status = getattr(getattr(e, "response", None), "status_code", None)
        reason = "HuggingFace rejected the token." if status in (401, 403) else "HuggingFace could not be reached."
        raise HTTPException(status_code=400, detail=f"Token verification failed: {reason} See the server log for details.")


class ChangeUsernameRequest(BaseModel):
    new_username: str


@auth_router.post("/change-username", dependencies=[Depends(require_step_up)])
def change_username(body: ChangeUsernameRequest):
    from dotenv import set_key
    username = body.new_username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username cannot be empty.")
    env_path = str(BASE_DIR / ".env")
    set_key(env_path, "DASHBOARD_USERNAME", username)
    os.environ["DASHBOARD_USERNAME"] = username
    return {"status": "ok"}


@auth_router.post("/logout-everywhere", dependencies=[Depends(require_step_up)])
def logout_everywhere(response: Response):
    from auth import COOKIE_NAME, STEP_UP_COOKIE_NAME, STEP_UP_COOKIE_PATH, bump_session_epoch

    bump_session_epoch()
    response.delete_cookie(COOKIE_NAME)
    response.delete_cookie(STEP_UP_COOKIE_NAME, path=STEP_UP_COOKIE_PATH)
    logger.info("All dashboard sessions revoked (logout everywhere)")
    return {"status": "ok"}


@auth_router.post("/rotate-app-secret", dependencies=[Depends(require_step_up)])
def rotate_app_secret():
    import secrets as _secrets
    from dotenv import set_key
    new_secret = _secrets.token_hex(32)
    env_path = str(BASE_DIR / ".env")
    set_key(env_path, "APP_SECRET_KEY", new_secret)
    os.environ["APP_SECRET_KEY"] = new_secret
    return {"status": "ok"}


class SaveSmtpSettingsRequest(BaseModel):
    smtp_host: str
    smtp_port: str
    smtp_user: str
    smtp_from: str
    smtp_pass: str = ""
    clear_smtp_pass: bool = False


@auth_router.post("/save-smtp-settings", dependencies=[Depends(require_step_up)])
def save_smtp_settings(body: SaveSmtpSettingsRequest):
    from dotenv import set_key
    env_path = str(BASE_DIR / ".env")
    fields = {
        "SMTP_HOST": body.smtp_host.strip(),
        "SMTP_PORT": body.smtp_port.strip(),
        "SMTP_USER": body.smtp_user.strip(),
        "SMTP_PASS": _secret_update(body.smtp_pass.strip(), body.clear_smtp_pass),
        "SMTP_FROM": body.smtp_from.strip(),
    }
    for key, val in fields.items():
        if val is None:
            continue
        set_key(env_path, key, val)
        os.environ[key] = val
    return {"status": "ok", "message": "Mail server settings saved."}


@auth_router.post("/send-test-email", dependencies=[Depends(require_step_up)])
def send_test_email():
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart

    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    account_email = os.environ.get("ACCOUNT_EMAIL", "").strip()
    if not smtp_host:
        raise HTTPException(status_code=400, detail="SMTP host is not configured.")
    if not account_email:
        raise HTTPException(status_code=400, detail="Account email is not set — configure it in User Account first.")

    smtp_port = int(os.environ.get("SMTP_PORT", "587") or "587")
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    smtp_from = (os.environ.get("SMTP_FROM", "").strip() or smtp_user) or "noreply@quantamental"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = "Quantamental — Mail Server Test"
    msg["From"] = smtp_from
    msg["To"] = account_email
    msg.attach(MIMEText("This is a test email from your Quantamental dashboard. Mail server is configured correctly.", "plain"))
    try:
        _smtp_send(smtp_host, smtp_port, smtp_user, smtp_pass, smtp_from, [account_email], msg)
        logger.info("Test email sent to %s", account_email)
        return {"status": "ok", "message": "Test email sent to %s." % account_email}
    except Exception as e:
        logger.warning("Test email failed: %s", e)
        raise HTTPException(status_code=500, detail="Send failed. See the server log for details.")
