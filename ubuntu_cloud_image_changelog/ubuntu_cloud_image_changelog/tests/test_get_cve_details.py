import io
import ssl
import unittest.mock as mock
import urllib.error

import pytest

from ubuntu_cloud_image_changelog import lib


def _http_error(url, code):
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs={}, fp=io.BytesIO())


def test_get_cve_details_retry():
    """Check that if fetching a CVE raises a transient error, _get_cve_details retries 5 times and re-raises it."""
    fake_url = "https://git.launchpad.net/ubuntu-cve-tracker/plain/active/somecve"
    with mock.patch("time.sleep"), mock.patch("urllib.request.urlopen", side_effect=Exception("Test")) as mock_urlopen:
        with pytest.raises(Exception, match="Test"):
            lib._get_cve_details("somecve")
    assert mock_urlopen.call_count == 5
    for call_args in mock_urlopen.call_args_list:
        assert call_args.args == (fake_url,)
        assert isinstance(call_args.kwargs["context"], ssl.SSLContext)


def test_get_cve_details_falls_back_on_404():
    """Check that if active returns 404 and retired succeeds, _get_cve_details returns the retired CVE lines."""
    active_url = "https://git.launchpad.net/ubuntu-cve-tracker/plain/active/CVE-2026-0001"
    retired_url = "https://git.launchpad.net/ubuntu-cve-tracker/plain/retired/CVE-2026-0001"
    # Fake HTTP response context manager returning a minimal CVE file body.
    mock_resp = mock.MagicMock()
    mock_resp.__enter__.return_value.read.return_value = b"Candidate: CVE-2026-0001\nPriority: medium\n"

    with mock.patch("time.sleep"), mock.patch(
        "urllib.request.urlopen", side_effect=[_http_error(active_url, 404), mock_resp]
    ) as mock_urlopen:
        lines = list(lib._get_cve_details("CVE-2026-0001"))

    assert lines == ["Candidate: CVE-2026-0001", "Priority: medium"]
    assert [c.args[0] for c in mock_urlopen.call_args_list] == [active_url, retired_url]


def test_get_cve_details_all_404_returns_empty():
    """Check that if active, retired, and ignored all return 404, _get_cve_details returns an empty result."""
    with mock.patch("time.sleep"), mock.patch(
        "urllib.request.urlopen",
        side_effect=lambda url, **kwargs: (_ for _ in ()).throw(_http_error(url, 404)),
    ) as mock_urlopen:
        lines = list(lib._get_cve_details("CVE-2026-9999"))

    assert lines == []
    assert mock_urlopen.call_count == 3


def test_get_cve_details_non_404_http_error_retries():
    """Check that if fetching a CVE fails with a non-404 HTTP error, _get_cve_details retries 5 times and raises it."""
    active_url = "https://git.launchpad.net/ubuntu-cve-tracker/plain/active/CVE-2026-0001"
    with mock.patch("time.sleep"), mock.patch(
        "urllib.request.urlopen",
        side_effect=lambda url, **kwargs: (_ for _ in ()).throw(_http_error(url, 421)),
    ) as mock_urlopen:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            lib._get_cve_details("CVE-2026-0001")

    assert exc_info.value.code == 421
    assert mock_urlopen.call_count == 5
    assert all(c.args == (active_url,) for c in mock_urlopen.call_args_list)
