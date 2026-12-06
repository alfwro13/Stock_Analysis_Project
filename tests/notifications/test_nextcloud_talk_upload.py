"""upload_file_webdav / share_file_to_talk log only a status code or exception class, never URL or exception text."""
import logging
from unittest.mock import MagicMock, patch

import requests

from notifications import nextcloud_talk

URL = "https://cloud.example"
LEAKY = "https://cloud.example/remote.php/dav/files/bot/x.png token"


def _http_error(status):
    err = requests.exceptions.HTTPError(LEAKY)
    err.response = MagicMock(status_code=status)
    return err


class TestUploadFileWebdav:
    def test_connection_error_logs_class_only(self, tmp_path, caplog):
        f = tmp_path / "a.png"
        f.write_bytes(b"x")
        with patch.object(nextcloud_talk.requests, "put", side_effect=requests.exceptions.ConnectionError(LEAKY)), \
                caplog.at_level(logging.DEBUG, logger="notifications.nextcloud_talk"):
            assert nextcloud_talk.upload_file_webdav(str(f), "a.png", URL, "bot", "pw") is False
        assert "ConnectionError" in caplog.text
        assert "cloud.example" not in caplog.text and "token" not in caplog.text

    def test_http_error_logs_status(self, tmp_path, caplog):
        f = tmp_path / "a.png"
        f.write_bytes(b"x")
        with patch.object(nextcloud_talk.requests, "put", side_effect=_http_error(403)), \
                caplog.at_level(logging.DEBUG, logger="notifications.nextcloud_talk"):
            assert nextcloud_talk.upload_file_webdav(str(f), "a.png", URL, "bot", "pw") is False
        assert "HTTP 403" in caplog.text
        assert "cloud.example" not in caplog.text


class TestShareFileToTalk:
    def test_connection_error_logs_class_only(self, caplog):
        with patch.object(nextcloud_talk.requests, "post", side_effect=requests.exceptions.ConnectionError(LEAKY)), \
                caplog.at_level(logging.DEBUG, logger="notifications.nextcloud_talk"):
            assert nextcloud_talk.share_file_to_talk("a.png", "tok", URL, "bot", "pw") is False
        assert "ConnectionError" in caplog.text
        assert "cloud.example" not in caplog.text and "token" not in caplog.text

    def test_http_error_logs_status(self, caplog):
        with patch.object(nextcloud_talk.requests, "post", side_effect=_http_error(403)), \
                caplog.at_level(logging.DEBUG, logger="notifications.nextcloud_talk"):
            assert nextcloud_talk.share_file_to_talk("a.png", "tok", URL, "bot", "pw") is False
        assert "HTTP 403" in caplog.text

    def test_non_200_ocs_status_logged(self, caplog):
        resp = MagicMock()
        resp.json.return_value = {"ocs": {"meta": {"statuscode": 404, "message": "secret msg"}}}
        with patch.object(nextcloud_talk.requests, "post", return_value=resp), \
                caplog.at_level(logging.DEBUG, logger="notifications.nextcloud_talk"):
            assert nextcloud_talk.share_file_to_talk("a.png", "tok", URL, "bot", "pw") is False
        assert "OCS status 404" in caplog.text
        assert "secret msg" not in caplog.text
