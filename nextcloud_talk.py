import logging
import os
import requests

from db.database import record_nextcloud_talk_attempt

logger = logging.getLogger(__name__)

def __noop_logger(*args, **kwargs):
    pass

def upload_file_webdav(local_path, remote_path, nextcloud_url, bot_username, app_password, log_message=__noop_logger):
    webdav_url = f"{nextcloud_url}/remote.php/dav/files/{bot_username}/{remote_path}"

    try:
        if not os.path.exists(local_path):
            log_message(f"❌ FATAL: Local file not found: {local_path}. Cannot upload.")
            return False

        with open(local_path, 'rb') as f:
            response = requests.put(
                webdav_url,
                data=f,
                auth=(bot_username, app_password),
                headers={"OCS-APIRequest": "true"},
                timeout=30
            )
            response.raise_for_status()
            log_message(f"✅ File uploaded successfully via WebDAV to /files/{bot_username}/{remote_path}")
            return True

    except requests.exceptions.RequestException as e:
        log_message(f"❌ FATAL WebDAV Upload Error: {e}")
        return False


def share_file_to_talk(remote_path, conversation_token, nextcloud_url, bot_username, app_password, log_message=__noop_logger):
    share_endpoint = f"{nextcloud_url}/ocs/v2.php/apps/files_sharing/api/v1/shares"

    share_path_clean = remote_path if remote_path.startswith('/') else f'/{remote_path}'

    share_payload = {
        "path": share_path_clean,
        "shareType": 10, # 10 = Talk Conversation
        "shareWith": conversation_token,
    }

    headers = {
        "OCS-APIRequest": "true",
        "Accept": "application/json"
    }

    try:
        response = requests.post(
            share_endpoint,
            data=share_payload,  
            auth=(bot_username, app_password),
            headers=headers,
            timeout=15
        )
        response.raise_for_status()

        response_data = response.json()
        if response_data.get('ocs', {}).get('meta', {}).get('statuscode') == 200:
            log_message(f"✅ File successfully shared to Talk.")
            return True
        else:
            message = response_data.get('ocs', {}).get('meta', {}).get('message', 'Unknown OCS share error.')
            log_message(f"❌ File Share Failed (OCS Error): {message}")
            return False

    except requests.exceptions.RequestException as e:
        log_message(f"❌ FATAL File Share Error: {e}")
        return False

NOTIFICATION_SENDER = "notification"
MCP_SENDER = "mcp"


def _credentials(config_data: dict, sender: str = NOTIFICATION_SENDER) -> tuple:
    # Env vars take precedence: credentials are never written to config.json, only .env/os.environ;
    # config_data is a fallback for callers that resolve credentials themselves.
    url = os.environ.get("NEXTCLOUD_URL") or config_data.get("NEXTCLOUD_URL", "")
    token = os.environ.get("NEXTCLOUD_CONVERSATION_TOKEN") or config_data.get("CONVERSATION_TOKEN", "")
    user = os.environ.get("NEXTCLOUD_BOT_USERNAME") or config_data.get("BOT_USERNAME", "")
    pwd = os.environ.get("NEXTCLOUD_APP_PASSWORD") or config_data.get("APP_PASSWORD", "")
    if sender == MCP_SENDER:
        # The MCP username and password fall back together so one account's name never pairs with another's password.
        mcp_user = os.environ.get("NEXTCLOUD_MCP_BOT_USERNAME", "")
        mcp_pwd = os.environ.get("NEXTCLOUD_MCP_APP_PASSWORD", "")
        if mcp_user and mcp_pwd:
            user, pwd = mcp_user, mcp_pwd
        token = os.environ.get("NEXTCLOUD_MCP_CONVERSATION_TOKEN") or token
    return url, token, user, pwd


def mcp_bot_pair_set() -> bool:
    return bool(os.environ.get("NEXTCLOUD_MCP_BOT_USERNAME") and os.environ.get("NEXTCLOUD_MCP_APP_PASSWORD"))


def credentials_missing(sender: str = NOTIFICATION_SENDER) -> list:
    names = ("NEXTCLOUD_URL", "NEXTCLOUD_CONVERSATION_TOKEN", "NEXTCLOUD_BOT_USERNAME", "NEXTCLOUD_APP_PASSWORD")
    return [name for name, value in zip(names, _credentials({}, sender)) if not value]


def is_configured(config_data: dict, sender: str = NOTIFICATION_SENDER) -> bool:
    return all(_credentials(config_data, sender))


def _record_attempt(ok: bool, error=None) -> None:
    try:
        record_nextcloud_talk_attempt(ok, error)
    except Exception as e:
        logger.warning("Could not record the Nextcloud Talk attempt: %s", e)


def send_text_message(message_text: str, config_data: dict, failure: dict | None = None, sender: str = NOTIFICATION_SENDER) -> bool:
    # A caller that must tell a rejection from an outage passes a dict; it receives the HTTP status.
    url, token, user, pwd = _credentials(config_data, sender)

    if not all([url, token, user, pwd]):
        return False

    api_endpoint = f"{url}/ocs/v2.php/apps/spreed/api/v1/chat/{token}"
    payload = {"message": message_text}
    headers = {
        "OCS-APIRequest": "true", 
        "Content-Type": "application/json", 
        "Accept": "application/json"
    }
    
    try:
        response = requests.post(
            api_endpoint, 
            headers=headers, 
            json=payload, 
            auth=(user, pwd), 
            timeout=10
        )
        response.raise_for_status()
    except Exception as e:
        # The exception text carries the request URL, which contains the conversation token.
        status = getattr(getattr(e, "response", None), "status_code", None)
        reason = f"HTTP {status}" if status else type(e).__name__
        if failure is not None:
            failure["status"] = status
        logger.error("Failed to send Nextcloud text message: %s", reason)
        _record_attempt(False, reason)
        return False
    _record_attempt(True)
    return True
