import contextlib
import datetime
import unittest
from unittest.mock import patch, MagicMock
from collections import namedtuple
import calculate_storage
import os
import psutil
import platform
import tempfile

DiskUsage = namedtuple("DiskUsage", "total used free percent")

class FakeIssueServer:
  API = "https://api.github.com/repos"

  def __init__(self, body, comments=None, queued_bodies=None, repo="test_repo", issue_number=1):
    self.body = body
    self.comments = list(comments or [])
    self.queued_bodies = list(queued_bodies or [])
    self.issue_url = f"{self.API}/{repo}/issues/{issue_number}"
    self.comment_url_prefix = f"{self.API}/{repo}/issues/comments/"
    self.requests = []
    self.intercept = None
    self._clock = 0
    self._next_id = 1000

  def _timestamp(self):
    self._clock += 1
    moment = datetime.datetime(2026, 12, 2) + datetime.timedelta(seconds=self._clock)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

  @staticmethod
  def _response(status, payload=None, text=""):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = payload
    response.text = text
    return response

  def _handle(self, method, url, kwargs):
    self.requests.append({"method": method, "url": url, **kwargs})
    if self.intercept is not None:
      response = self.intercept(self, method, url)
      if response is not None:
        return response
    if url == self.issue_url and method == "GET":
      body = self.queued_bodies.pop(0) if self.queued_bodies else self.body
      return self._response(200, {"body": body})
    if url == self.issue_url and method == "PATCH":
      self.body = kwargs["json"]["body"]
      return self._response(200, {"body": self.body})
    if url == f"{self.issue_url}/comments" and method == "GET":
      params = kwargs["params"]
      start = (params["page"] - 1) * params["per_page"]
      page = self.comments[start:start + params["per_page"]]
      return self._response(200, [{"author_association": "OWNER", **comment} for comment in page])
    if url == f"{self.issue_url}/comments" and method == "POST":
      comment = {"id": self._next_id, "body": kwargs["json"]["body"], "updated_at": self._timestamp()}
      self._next_id += 1
      self.comments.append(comment)
      return self._response(201, comment)
    if method == "PATCH" and url.startswith(self.comment_url_prefix):
      comment_id = int(url[len(self.comment_url_prefix):])
      for comment in self.comments:
        if comment["id"] == comment_id:
          comment["body"] = kwargs["json"]["body"]
          comment["updated_at"] = self._timestamp()
          return self._response(200, comment)
      return self._response(404, text="Not Found")
    raise AssertionError(f"Unexpected request: {method} {url}")

  def get(self, url, **kwargs):
    return self._handle("GET", url, kwargs)

  def patch(self, url, **kwargs):
    return self._handle("PATCH", url, kwargs)

  def post(self, url, **kwargs):
    return self._handle("POST", url, kwargs)

  @contextlib.contextmanager
  def patched(self):
    def record_sleep(seconds):
      self.requests.append({"method": "SLEEP", "url": seconds})

    with patch.multiple("calculate_storage.requests", get=self.get, patch=self.patch, post=self.post), \
         patch("calculate_storage.time.sleep", side_effect=record_sleep) as sleep, \
         patch("calculate_storage.random.uniform", side_effect=lambda low, high: high) as uniform:
      self.sleep = sleep
      self.uniform = uniform
      yield

  def sleeps(self):
    return [r["url"] for r in self.requests if r["method"] == "SLEEP"]

  def sent(self, method, url=None):
    return [r for r in self.requests if r["method"] == method and (url is None or r["url"] == url)]

  def body_patches(self):
    return self.sent("PATCH", self.issue_url)

  def comment_writes(self):
    return [
      r for r in self.requests
      if (r["method"] == "POST" and r["url"] == f"{self.issue_url}/comments")
      or (r["method"] == "PATCH" and r["url"].startswith(self.comment_url_prefix))
    ]

class TestCalculateStorage(unittest.TestCase):
  def _cleanup_logging_handlers(self):
    root_logger = calculate_storage.logging.getLogger()
    for handler in list(root_logger.handlers):
      root_logger.removeHandler(handler)
      if hasattr(handler, "close"):
        handler.close()
  def test_github_issue_update(self):
    server = FakeIssueServer("| ✅ | TEST_COMPUTER | C: | 50% | 100 GB (SSD) | <!-- calculate-storage#TEST_COMPUTER#C -->")

    with server.patched():
      github_issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      usage = MagicMock()
      usage.used = 50 * 1024 * 1024 * 1024  # 50 GB
      usage.total = 100 * 1024 * 1024 * 1024  # 100 GB
      usage.percent = 50

      result = github_issue.update_storage_row("TEST_COMPUTER", "C", usage)
      self.assertTrue(result)

      github_issue.update_issue_body()
    self.assertEqual(len(server.body_patches()), 1)

  @patch('calculate_storage.psutil.disk_usage')
  @patch('calculate_storage.get_real_hostname')
  @patch('calculate_storage.get_github_token')
  @patch('calculate_storage.GitHubIssue')
  def test_main(self, MockGitHubIssue, mock_get_github_token, mock_get_real_hostname, mock_disk_usage):
    mock_get_real_hostname.return_value = "TEST_COMPUTER"
    mock_get_github_token.return_value = "test_token"

    mock_issue_instance = MockGitHubIssue.return_value
    mock_issue_instance.get_computer_drives.return_value = ["C"]
    mock_issue_instance.update_storage_row.return_value = True
    mock_issue_instance.get_human_readable_size.return_value = "50 GB"

    mock_disk_usage.return_value = DiskUsage(
      total=100 * 1024 * 1024 * 1024,  # 100 GB
      used=50 * 1024 * 1024 * 1024,   # 50 GB
      free=50 * 1024 * 1024 * 1024,   # 50 GB
      percent=50
    )

    tmpdir = tempfile.TemporaryDirectory()
    try:
      with patch.dict(os.environ, {"CALCULATE_STORAGE_LOG_DIR": tmpdir.name}):
        with patch('sys.argv', ["calculate_storage.py", "1"]):
          exit_status = calculate_storage.main()

      self.assertEqual(exit_status, 0)
      mock_issue_instance.update_storage_row.assert_called_once_with("TEST_COMPUTER", "C", mock_disk_usage.return_value)
      mock_issue_instance.update_issue_body.assert_called_once()
    finally:
      self._cleanup_logging_handlers()
      tmpdir.cleanup()

  @patch('calculate_storage.is_valid_issue_number', return_value=False)
  def test_main_invalid_issue_number(self, mock_is_valid_issue_number):
    with patch('calculate_storage.setup_logging', return_value="unused.log"):
      with patch('sys.argv', ["calculate_storage.py", "invalid"]):
        with self.assertLogs(level='INFO') as log:
          exit_status = calculate_storage.main()
          self.assertTrue(any("Invalid issue number" in message for message in log.output))
    self.assertEqual(exit_status, 1)

  def test_main_missing_issue_number(self):
    with patch('calculate_storage.setup_logging', return_value="unused.log"):
      with patch('sys.argv', ["calculate_storage.py"]):
        with self.assertLogs(level='INFO') as log:
          exit_status = calculate_storage.main()
          self.assertTrue(any("Please input issue number" in message for message in log.output))
    self.assertEqual(exit_status, 1)

  @patch('calculate_storage.get_real_hostname', return_value="TEST_COMPUTER")
  @patch('calculate_storage.get_github_token', return_value="test_token")
  @patch('calculate_storage.GitHubIssue')
  def test_main_no_drives(self, MockGitHubIssue, mock_get_github_token, mock_get_real_hostname):
    mock_issue_instance = MockGitHubIssue.return_value
    mock_issue_instance.get_computer_drives.return_value = []

    tmpdir = tempfile.TemporaryDirectory()
    try:
      with patch.dict(os.environ, {"CALCULATE_STORAGE_LOG_DIR": tmpdir.name}):
        with patch('sys.argv', ["calculate_storage.py", "1"]):
          exit_status = calculate_storage.main()

      self.assertEqual(exit_status, 1)
      mock_issue_instance.update_issue_body.assert_not_called()
    finally:
      self._cleanup_logging_handlers()
      tmpdir.cleanup()

  @patch('calculate_storage.requests.get')
  def test_get_issue_body(self, mock_get):
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"body": "Test issue body"}
    mock_get.return_value = mock_response

    issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
    self.assertEqual(issue.body, "Test issue body")
    mock_get.assert_called_once_with(
      "https://api.github.com/repos/test_repo/issues/1",
      headers={"Authorization": "token test_token"},
      timeout=(5, 30)
    )

  @patch('calculate_storage.requests.get')
  def test_get_issue_body_failure(self, mock_get):
    mock_response = MagicMock()
    mock_response.status_code = 404
    mock_response.text = "Not Found"
    mock_get.return_value = mock_response

    with self.assertRaises(Exception) as context:
      calculate_storage.GitHubIssue("test_repo", 1, "test_token")
    self.assertIn("Failed to get issue body", str(context.exception))

  @patch('calculate_storage.requests.get')
  def test_get_issue_body_api_error(self, mock_get):
    mock_get.return_value.status_code = 500
    mock_get.return_value.text = "Internal Server Error"

    with self.assertRaises(Exception) as context:
      calculate_storage.GitHubIssue("test_repo", 1, "test_token")
    self.assertIn("Failed to get issue body", str(context.exception))

  def _single_row_issue(self):
    usage = DiskUsage(total=100 * 1024**3, used=50 * 1024**3, free=50 * 1024**3, percent=50)
    issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
    self.assertTrue(issue.update_storage_row("HOST", "C", usage))
    return issue

  def test_update_issue_body(self):
    server = FakeIssueServer("| 🔴 | HOST | C | 99% | 1 GB (SSD) | <!-- calculate-storage#HOST#C -->")
    with server.patched():
      issue = self._single_row_issue()
      result = issue.update_issue_body()
    self.assertTrue(result)
    patches = server.body_patches()
    self.assertEqual(len(patches), 1)
    self.assertEqual(patches[0]["headers"], {"Authorization": "token test_token"})
    self.assertEqual(patches[0]["timeout"], (5, 30))
    self.assertEqual(
      patches[0]["json"],
      {"body": "| ✅ | HOST | C | 50.00 GB (50%) | 100.00 GB (SSD) | <!-- calculate-storage#HOST#C -->"}
    )

  @patch('calculate_storage.get_github_token', return_value="test_token")
  @patch('calculate_storage.requests.get', side_effect=calculate_storage.requests.exceptions.Timeout("secret detail"))
  def test_main_get_timeout_returns_failure(self, mock_get, mock_get_github_token):
    with patch('calculate_storage.setup_logging', return_value="unused.log"):
      with patch.dict(os.environ, {"GITHUB_REPOSITORY": "book000/book000"}):
        with patch('sys.argv', ["calculate_storage.py", "1"]):
          with self.assertLogs(level='ERROR') as log:
            exit_status = calculate_storage.main()
    self.assertEqual(exit_status, 1)
    self.assertIn("GitHub API GET request failed (Timeout)", log.output[0])
    self.assertNotIn("secret detail", log.output[0])
    mock_get.assert_called_once_with(
      "https://api.github.com/repos/book000/book000/issues/1",
      headers={"Authorization": "token test_token"},
      timeout=(5, 30)
    )

  @patch('calculate_storage.save_results')
  @patch('calculate_storage.psutil.disk_usage', return_value=DiskUsage(total=100 * 1024, used=50 * 1024, free=50 * 1024, percent=50))
  @patch('calculate_storage.get_real_hostname', return_value="TEST_COMPUTER")
  @patch('calculate_storage.get_github_token', return_value="test_token")
  def test_main_patch_timeout_returns_failure(self, mock_get_github_token, mock_get_real_hostname, mock_disk_usage, mock_save_results):
    server = FakeIssueServer(
      "| ✅ | TEST_COMPUTER | C: | 50% | 100.00 KB (SSD) | <!-- calculate-storage#TEST_COMPUTER#C -->",
      repo="book000/book000"
    )

    def intercept(server, method, url):
      if method == "PATCH" and url == server.issue_url:
        raise calculate_storage.requests.exceptions.Timeout("secret detail")

    server.intercept = intercept
    with patch('calculate_storage.setup_logging', return_value="unused.log"):
      with patch.dict(os.environ, {"GITHUB_REPOSITORY": "book000/book000"}):
        with patch('sys.argv', ["calculate_storage.py", "1"]):
          with server.patched():
            with self.assertLogs(level='ERROR') as log:
              exit_status = calculate_storage.main()
    self.assertEqual(exit_status, 1)
    self.assertIn("GitHub API PATCH request failed (Timeout)", log.output[0])
    self.assertNotIn("secret detail", log.output[0])
    patches = server.body_patches()
    self.assertEqual(len(patches), 2)
    self.assertEqual(patches[0]["headers"], {"Authorization": "token test_token"})
    self.assertEqual(patches[0]["timeout"], (5, 30))
    self.assertEqual(
      patches[0]["json"],
      {"body": "| ✅ | TEST_COMPUTER | C: | 50.00 KB (50%) | 100.00 KB (SSD) | <!-- calculate-storage#TEST_COMPUTER#C -->"}
    )

  @patch('calculate_storage.save_results')
  @patch('calculate_storage.psutil.disk_usage', return_value=DiskUsage(total=100 * 1024, used=50 * 1024, free=50 * 1024, percent=50))
  @patch('calculate_storage.get_real_hostname', return_value="TEST_COMPUTER")
  @patch('calculate_storage.get_github_token', return_value="test_token")
  def test_main_refresh_get_timeout_returns_failure(self, mock_get_github_token, mock_get_real_hostname, mock_disk_usage, mock_save_results):
    server = FakeIssueServer(
      "| ✅ | TEST_COMPUTER | C: | 50% | 100.00 KB (SSD) | <!-- calculate-storage#TEST_COMPUTER#C -->",
      repo="book000/book000"
    )

    def intercept(server, method, url):
      if method == "GET" and url == server.issue_url and len(server.sent("GET", server.issue_url)) >= 2:
        raise calculate_storage.requests.exceptions.Timeout("secret detail")

    server.intercept = intercept
    with patch('calculate_storage.setup_logging', return_value="unused.log"):
      with patch.dict(os.environ, {"GITHUB_REPOSITORY": "book000/book000"}):
        with patch('sys.argv', ["calculate_storage.py", "1"]):
          with server.patched():
            with self.assertLogs(level='ERROR') as log:
              exit_status = calculate_storage.main()
    self.assertEqual(exit_status, 1)
    self.assertIn("GitHub API GET request failed (Timeout)", log.output[0])
    self.assertNotIn("secret detail", log.output[0])
    self.assertEqual(len(server.sent("GET", server.issue_url)), 3)

  def _assert_body_patch_status_raises(self, status, text):
    server = FakeIssueServer("| 🔴 | HOST | C | 99% | 1 GB (SSD) | <!-- calculate-storage#HOST#C -->")

    def intercept(server, method, url):
      if method == "PATCH" and url == server.issue_url:
        return server._response(status, text=text)

    server.intercept = intercept
    with server.patched():
      issue = self._single_row_issue()
      with self.assertRaises(Exception) as context:
        issue.update_issue_body()
    self.assertEqual(str(context.exception), f"Failed to update issue body: {text}")

  def test_update_issue_body_failure(self):
    self._assert_body_patch_status_raises(400, "Bad Request")

  def test_update_issue_body_api_error(self):
    self._assert_body_patch_status_raises(500, "Internal Server Error")

  def test_get_human_readable_size(self):
    with patch.object(calculate_storage.GitHubIssue, '_GitHubIssue__get_issue_body', return_value="Mocked body"):
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      self.assertEqual(issue.get_human_readable_size(1024), "1.00 KB")
      self.assertEqual(issue.get_human_readable_size(1048576), "1.00 MB")
      self.assertEqual(issue.get_human_readable_size(1073741824), "1.00 GB")

  SIZE_EXPECTATIONS = (
    (0, "0.00 B"),
    (512, "512.00 B"),
    (1023, "1023.00 B"),
    (1024, "1.00 KB"),
    (1024**4, "1.00 TB"),
    (1024**5, "1.00 PB"),
    (1024**6, "1024.00 PB"),
  )

  def test_get_human_readable_size_covers_bytes_to_petabytes_without_raising(self):
    with patch.object(calculate_storage.GitHubIssue, '_GitHubIssue__get_issue_body', return_value="Mocked body"):
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      for size, expected in self.SIZE_EXPECTATIONS:
        with self.subTest(size):
          self.assertEqual(issue.get_human_readable_size(size), expected)

  def test_every_formatted_size_is_loaded_as_a_managed_row(self):
    for _, size in self.SIZE_EXPECTATIONS:
      with self.subTest(size):
        body = f"| ✅ | HOST | C | {size} (50%) | {size} (SSD) | <!-- calculate-storage#HOST#C -->"
        with patch.object(calculate_storage.GitHubIssue, '_GitHubIssue__get_issue_body', return_value=body):
          issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
        self.assertEqual(len(issue.storage_rows), 1)
        self.assertEqual(issue.storage_rows[0]["markdown"]["size"], size)

  def test_row_written_in_bytes_is_loaded_again_by_the_next_run(self):
    server = FakeIssueServer(ROW_C)
    usage = DiskUsage(total=512, used=256, free=256, percent=50)
    with server.patched():
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      self.assertTrue(issue.update_storage_row("HOST", "C", usage))
      issue.update_issue_body()

    next_run = FakeIssueServer(server.body)
    with next_run.patched():
      reloaded = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
    self.assertEqual(len(reloaded.storage_rows), 1)
    self.assertEqual(reloaded.storage_rows[0]["markdown"]["size"], "512.00 B")

  def test_get_storage_rows_rejects_unit_outside_the_contract(self):
    body = "| ✅ | HOST | C | 50% | 1.00 XB (SSD) | <!-- calculate-storage#HOST#C -->"
    with patch.object(calculate_storage.GitHubIssue, '_GitHubIssue__get_issue_body', return_value=body):
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
    self.assertEqual(len(issue.storage_rows), 0)

  @patch('psutil.disk_usage')
  def test_update_storage_row(self, mock_disk_usage):
    mock_disk_usage.return_value = DiskUsage(total=1000000000, used=900000000, free=100000000, percent=91)
    with patch.object(calculate_storage.GitHubIssue, '_GitHubIssue__get_issue_body', return_value="Mocked body"):
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      issue.storage_rows = [
        {
          "computer_name": "test_computer",
          "drive": "C",
          "markdown": {
            "computer_name": "test_computer",
            "drive": "C",
            "checkmark": "",
            "used": "",
            "size": "",
            "drive_type": "SSD"
          }
        }
      ]
      result = issue.update_storage_row("test_computer", "C", mock_disk_usage.return_value)
      self.assertTrue(result)
      self.assertEqual(issue.storage_rows[0]["markdown"]["checkmark"], "🔴")

  def test_get_computer_drives(self):
    with patch.object(calculate_storage.GitHubIssue, '_GitHubIssue__get_issue_body', return_value="Mocked body"):
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      issue.storage_rows = [
        {"computer_name": "test_computer", "drive": "C"},
        {"computer_name": "test_computer", "drive": "D"},
        {"computer_name": "other_computer", "drive": "E"}
      ]
      drives = issue.get_computer_drives("test_computer")
      self.assertEqual(drives, ["C", "D"])

  def test_is_valid_issue_number(self):
    self.assertTrue(calculate_storage.is_valid_issue_number("123"))
    self.assertFalse(calculate_storage.is_valid_issue_number(None))
    self.assertFalse(calculate_storage.is_valid_issue_number("abc"))

  @patch('os.path.exists', return_value=True)
  @patch('builtins.open', new_callable=unittest.mock.mock_open, read_data='test_token')
  def test_get_github_token(self, mock_open, mock_exists):
    token = calculate_storage.get_github_token()
    self.assertEqual(token, "test_token")
    mock_open.assert_called_once_with(os.path.expanduser("data/github_token.txt"), "r", encoding="utf-8")

  @patch('os.path.exists', return_value=False)
  def test_get_github_token_file_not_exists(self, mock_exists):
    with self.assertRaises(Exception) as context:
      calculate_storage.get_github_token()
    self.assertIn("Please create data/github_token.txt", str(context.exception))

  @patch('builtins.open', new_callable=unittest.mock.mock_open)
  def test_save_results(self, mock_open):
    calculate_storage.save_results("test_host", [{"key": "value"}])
    mock_open.assert_called_once()

  @patch('builtins.open', side_effect=IOError("File write error"))
  def test_save_results_file_error(self, mock_open):
    with self.assertRaises(IOError):
      calculate_storage.save_results("test_host", [{"key": "value"}])

  @patch('os.path.exists', return_value=False)
  @patch('os.makedirs', side_effect=OSError("Permission denied"))
  def test_save_results_directory_error(self, mock_makedirs, mock_exists):
    with self.assertRaises(OSError) as context:
      calculate_storage.save_results("test_host", [{"key": "value"}])
    self.assertIn("Permission denied", str(context.exception))

  def test_setup_logging_writes_file(self):
    root_logger = calculate_storage.logging.getLogger()
    for handler in list(root_logger.handlers):
      root_logger.removeHandler(handler)

    tmpdir = tempfile.TemporaryDirectory()
    try:
      with patch.dict(os.environ, {"CALCULATE_STORAGE_LOG_DIR": tmpdir.name}):
        log_path = calculate_storage.setup_logging()
        calculate_storage.logging.info("test log message")
        for handler in root_logger.handlers:
          if hasattr(handler, "flush"):
            handler.flush()

        self.assertTrue(os.path.exists(log_path))
        with open(log_path, "r", encoding="utf-8") as f:
          contents = f.read()
        self.assertIn("test log message", contents)
    finally:
      self._cleanup_logging_handlers()
      tmpdir.cleanup()

  @patch('calculate_storage.os.makedirs', side_effect=OSError("Permission denied"))
  def test_setup_logging_directory_error(self, mock_makedirs):
    tmpdir = tempfile.TemporaryDirectory()
    try:
      with patch.dict(os.environ, {"CALCULATE_STORAGE_LOG_DIR": tmpdir.name}):
        with self.assertRaises(OSError) as context:
          calculate_storage.setup_logging()
        self.assertIn("Failed to create log directory", str(context.exception))
    finally:
      self._cleanup_logging_handlers()
      tmpdir.cleanup()

  @patch('calculate_storage.get_github_token')
  @patch('psutil.disk_usage', side_effect=OSError("Disk error"))
  def test_main_disk_usage_error(self, mock_disk_usage, mock_get_github_token):
    mock_get_github_token.return_value = "test_token"
    tmpdir = tempfile.TemporaryDirectory()
    try:
      with patch.dict(os.environ, {"CALCULATE_STORAGE_LOG_DIR": tmpdir.name}):
        with patch('sys.argv', ["calculate_storage.py", "1"]):
          with patch('calculate_storage.get_real_hostname', return_value="TEST_COMPUTER"):
            with patch('calculate_storage.GitHubIssue') as MockGitHubIssue:
              mock_issue_instance = MockGitHubIssue.return_value
              mock_issue_instance.get_computer_drives.return_value = ["C"]

              exit_status = calculate_storage.main()
              self.assertEqual(exit_status, 0)
              mock_issue_instance.update_storage_row.assert_not_called()
    finally:
      self._cleanup_logging_handlers()
      tmpdir.cleanup()

  @patch('calculate_storage.os.name', 'nt')
  @patch('calculate_storage.os.environ', {'COMPUTERNAME': 'TEST_WINDOWS'})
  def test_get_real_hostname_windows(self):
    hostname = calculate_storage.get_real_hostname()
    self.assertEqual(hostname, 'TEST_WINDOWS')

  @patch('calculate_storage.socket.gethostname', return_value='FALLBACK_HOST')
  @patch('calculate_storage.os.name', 'nt')
  @patch('calculate_storage.os.environ', {})
  def test_get_real_hostname_windows_unset(self, mock_gethostname):
    self.assertEqual(calculate_storage.get_real_hostname(), 'FALLBACK_HOST')

  @patch('calculate_storage.socket.gethostname', return_value='FALLBACK_HOST')
  @patch('calculate_storage.os.name', 'nt')
  @patch('calculate_storage.os.environ', {'COMPUTERNAME': ''})
  def test_get_real_hostname_windows_empty(self, mock_gethostname):
    self.assertEqual(calculate_storage.get_real_hostname(), 'FALLBACK_HOST')

  @patch('calculate_storage.os.name', 'posix')
  @patch('calculate_storage.os')
  def test_get_real_hostname_unix(self, mock_os):
    mock_os.uname.return_value = ('Linux', 'TEST_UNIX', '5.10.0', '#1 SMP', 'x86_64')
    hostname = calculate_storage.get_real_hostname()
    self.assertEqual(hostname, 'TEST_UNIX')

  def test_get_storage_rows_malformed_line(self):
    with patch.object(calculate_storage.GitHubIssue, '_GitHubIssue__get_issue_body', return_value="Malformed line | with | incorrect | format <!-- calculate-storage#test_computer#C -->"):
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      # The malformed line should be skipped, resulting in an empty storage_rows
      self.assertEqual(len(issue.storage_rows), 0)

  def test_get_storage_rows_invalid_size_format(self):
    with patch.object(calculate_storage.GitHubIssue, '_GitHubIssue__get_issue_body', return_value="| ✅ | test_computer | C | 50% | Invalid Size Format | <!-- calculate-storage#test_computer#C -->"):
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      # The line with invalid size format should be skipped
      self.assertEqual(len(issue.storage_rows), 0)

  def _update_and_get_patched_body(self, bodies):
    usage = MagicMock()
    usage.used = 50 * 1024 * 1024 * 1024
    usage.total = 100 * 1024 * 1024 * 1024
    usage.percent = 50

    server = FakeIssueServer(bodies[-1], queued_bodies=bodies[:-1])
    with server.patched():
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      self.assertTrue(issue.update_storage_row("HOST", "C", usage))
      issue.update_issue_body()
    return server.body_patches()[-1]["json"]["body"]

  def test_update_issue_body_keeps_marker_row_with_wrong_column_count(self):
    valid = "| 🔴 | HOST | C | 99% | 1 GB (SSD) | <!-- calculate-storage#HOST#C -->"
    malformed = "Malformed | with | incorrect | format <!-- calculate-storage#HOST#D -->"
    body = f"header\n{valid}\n{malformed}\nfooter"

    patched = self._update_and_get_patched_body([body, body])

    self.assertEqual(
      patched,
      "header\n"
      "| ✅ | HOST | C | 50.00 GB (50%) | 100.00 GB (SSD) | <!-- calculate-storage#HOST#C -->\n"
      f"{malformed}\n"
      "footer"
    )

  def test_update_issue_body_keeps_marker_row_with_invalid_size_column(self):
    valid = "| 🔴 | HOST | C | 99% | 1 GB (SSD) | <!-- calculate-storage#HOST#C -->"
    invalid_size = "| ✅ | HOST | D | 50% | Invalid Size Format | <!-- calculate-storage#HOST#D -->"
    body = f"{valid}\n{invalid_size}"

    patched = self._update_and_get_patched_body([body, body])

    self.assertEqual(
      patched,
      "| ✅ | HOST | C | 50.00 GB (50%) | 100.00 GB (SSD) | <!-- calculate-storage#HOST#C -->\n"
      f"{invalid_size}"
    )

  def test_update_issue_body_keeps_marker_row_added_after_initial_fetch(self):
    valid = "| 🔴 | HOST | C | 99% | 1 GB (SSD) | <!-- calculate-storage#HOST#C -->"
    added = "| ✅ | OTHER | E | 10.00 GB (10%) | 100.00 GB (HDD) | <!-- calculate-storage#OTHER#E -->"

    patched = self._update_and_get_patched_body([valid, f"{valid}\n{added}"])

    self.assertEqual(
      patched,
      "| ✅ | HOST | C | 50.00 GB (50%) | 100.00 GB (SSD) | <!-- calculate-storage#HOST#C -->\n"
      f"{added}"
    )

  def test_update_issue_body_keeps_existing_other_host_row_changed_after_fetch(self):  # noqa: E111,E501
    local = "| 🔴 | HOST | C | 99% | 1 GB (SSD) | <!-- calculate-storage#HOST#C -->"  # noqa: E501
    old = "| ✅ | OTHER | E | 20% | 100 GB (HDD) | <!-- calculate-storage#OTHER#E -->"  # noqa: E501
    fresh = "| ✅ | OTHER | E | 80% | 100 GB (HDD) | <!-- calculate-storage#OTHER#E -->"  # noqa: E501

    patched = self._update_and_get_patched_body([f"{local}\n{old}", f"{local}\n{fresh}"])  # noqa: E501

    self.assertEqual(
      patched,
      "| ✅ | HOST | C | 50.00 GB (50%) | 100.00 GB (SSD) | <!-- calculate-storage#HOST#C -->\n"  # noqa: E501
      f"{fresh}"
    )

  def test_only_successful_updates_are_merged_and_cleared_after_patch(self):  # noqa: E111,E501
    first = "| ✅ | HOST | C | 20% | 100 GB (SSD) | <!-- calculate-storage#HOST#C -->"  # noqa: E501
    second = "| ✅ | HOST | D | 20% | 100 GB (HDD) | <!-- calculate-storage#HOST#D -->"  # noqa: E501
    fresh_first = first.replace("20%", "80%")
    body = f"{first}\n{second}"
    usage = DiskUsage(total=100 * 1024**3, used=50 * 1024**3, free=50 * 1024**3, percent=50)  # noqa: E501

    server = FakeIssueServer(body)
    with server.patched():
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      self.assertTrue(issue.update_storage_row("HOST", "C", usage))
      self.assertTrue(issue.update_storage_row("HOST", "D", usage))
      self.assertFalse(issue.update_storage_row("HOST", "E", usage))
      issue.update_issue_body()
      patched = server.body_patches()[-1]["json"]["body"]
      self.assertIn("50.00 GB (50%) | 100.00 GB (SSD)", patched)
      self.assertIn("50.00 GB (50%) | 100.00 GB (HDD)", patched)
      self.assertEqual(issue.dirty_rows, set())
      writes_after_first_update = len(server.comment_writes())
      server.body = f"{fresh_first}\n{second}"
      issue.update_issue_body()
      self.assertEqual(len(server.comment_writes()), writes_after_first_update)
      self.assertEqual(issue.dirty_rows, set())

ROW_C = "| 🔴 | HOST | C | 99% | 1 GB (SSD) | <!-- calculate-storage#HOST#C -->"
RECORD_MARKER_C = "<!-- calculate-storage-record#HOST#C -->"
RECORD_C = RECORD_MARKER_C + '\n{"checkmark": "✅", "used": "50.00 GB (50%)", "size": "100.00 GB"}'
OLD_TIMESTAMP = "2026-01-01T00:00:00Z"

class TestRecordComments(unittest.TestCase):
  def _issue(self, server):
    with server.patched():
      return calculate_storage.GitHubIssue("test_repo", 1, "test_token")

  def _upsert(self, server):
    usage = DiskUsage(total=100 * 1024**3, used=50 * 1024**3, free=50 * 1024**3, percent=50)
    with server.patched():
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      self.assertTrue(issue.update_storage_row("HOST", "C", usage))
      issue._GitHubIssue__upsert_records()

  def test_upsert_creates_record_comment(self):
    server = FakeIssueServer(ROW_C)

    self._upsert(server)

    writes = server.comment_writes()
    self.assertEqual(len(writes), 1)
    self.assertEqual(writes[0]["method"], "POST")
    self.assertEqual(writes[0]["url"], f"{server.issue_url}/comments")
    self.assertEqual(writes[0]["json"], {"body": RECORD_C})
    self.assertEqual(writes[0]["headers"], {"Authorization": "token test_token"})
    self.assertEqual(writes[0]["timeout"], (5, 30))
    self.assertEqual(server.body_patches(), [])

  def test_upsert_edits_existing_record_instead_of_creating_another(self):
    old = RECORD_MARKER_C + '\n{"checkmark": "🔴", "used": "99.00 GB (99%)", "size": "100.00 GB"}'
    server = FakeIssueServer(ROW_C, comments=[{"id": 7, "body": old, "updated_at": OLD_TIMESTAMP}])

    self._upsert(server)

    writes = server.comment_writes()
    self.assertEqual(len(writes), 1)
    self.assertEqual(writes[0]["method"], "PATCH")
    self.assertEqual(writes[0]["url"], f"{server.comment_url_prefix}7")
    self.assertEqual(writes[0]["json"], {"body": RECORD_C})

  def test_upsert_writes_nothing_when_record_values_are_identical(self):
    for name, body in (("exact", RECORD_C), ("crlf", RECORD_C.replace("\n", "\r\n"))):
      with self.subTest(name):
        server = FakeIssueServer(ROW_C, comments=[{"id": 7, "body": body, "updated_at": OLD_TIMESTAMP}])

        self._upsert(server)

        self.assertEqual(server.comment_writes(), [])

  def test_upsert_writes_records_only_for_dirty_rows(self):
    other = "| ✅ | OTHER | E | 10.00 GB (10%) | 100.00 GB (HDD) | <!-- calculate-storage#OTHER#E -->"
    server = FakeIssueServer(f"{ROW_C}\n{other}")

    self._upsert(server)

    self.assertEqual([w["json"]["body"] for w in server.comment_writes()], [RECORD_C])

  def test_list_comments_follows_pagination(self):
    for count, expected_pages in ((120, [1, 2]), (100, [1, 2])):
      with self.subTest(count=count):
        comments = [{"id": i, "body": f"c{i}", "updated_at": OLD_TIMESTAMP} for i in range(1, count + 1)]
        server = FakeIssueServer(ROW_C, comments=comments)
        issue = self._issue(server)

        with server.patched():
          listed = issue._GitHubIssue__list_comments()

        self.assertEqual([c["id"] for c in listed], list(range(1, count + 1)))
        params = [r["params"] for r in server.sent("GET", f"{server.issue_url}/comments")]
        self.assertEqual(params, [{"per_page": 100, "page": page} for page in expected_pages])

  def test_list_comments_drops_comments_without_integer_id(self):
    comments = [
      {"id": "5", "body": "a", "updated_at": OLD_TIMESTAMP},
      {"id": True, "body": "b", "updated_at": OLD_TIMESTAMP},
      {"id": 6, "body": "c", "updated_at": OLD_TIMESTAMP},
    ]
    server = FakeIssueServer(ROW_C, comments=comments)
    issue = self._issue(server)

    with server.patched():
      listed = issue._GitHubIssue__list_comments()

    self.assertEqual([c["id"] for c in listed], [6])

  def test_list_comments_failure_names_the_operation(self):
    server = FakeIssueServer(ROW_C)
    issue = self._issue(server)
    server.intercept = lambda s, method, url: s._response(500, text="boom") if url.endswith("/comments") else None

    with server.patched():
      with self.assertRaises(Exception) as context:
        issue._GitHubIssue__list_comments()

    self.assertEqual(str(context.exception), "Failed to list issue comments: boom")

  def _find(self, comments, keys=(("HOST", "C"),)):
    issue = self._issue(FakeIssueServer(ROW_C))
    return issue._GitHubIssue__find_records([{"author_association": "OWNER", **c} for c in comments], set(keys))

  def test_records_from_untrusted_authors_are_ignored(self):
    for association in ("NONE", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "MANNEQUIN", None):
      with self.subTest(association):
        comment = {"id": 7, "body": RECORD_C, "updated_at": OLD_TIMESTAMP, "author_association": association}

        self.assertEqual(self._find([comment]), {})

  def test_records_from_every_trusted_association_are_used(self):
    for association in ("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"):
      with self.subTest(association):
        comment = {"id": 7, "body": RECORD_C, "updated_at": OLD_TIMESTAMP, "author_association": association}

        self.assertEqual(list(self._find([comment])), [("HOST", "C")])

  def test_upsert_creates_its_own_record_instead_of_editing_an_untrusted_lookalike(self):
    forged = {"id": 7, "body": RECORD_C.replace("50.00", "1.00"), "updated_at": "2026-12-01T00:00:00Z", "author_association": "NONE"}
    server = FakeIssueServer(ROW_C, comments=[forged])

    self._upsert(server)

    writes = server.comment_writes()
    self.assertEqual([w["method"] for w in writes], ["POST"])
    self.assertEqual(writes[0]["json"], {"body": RECORD_C})

  def test_find_records_returns_validated_values(self):
    found = self._find([{"id": 7, "body": RECORD_C.replace("\n", "\r\n"), "updated_at": OLD_TIMESTAMP}])

    self.assertEqual(found, {("HOST", "C"): {"id": 7, "values": {"checkmark": "✅", "used": "50.00 GB (50%)", "size": "100.00 GB"}}})

  def test_find_records_accepts_bytes_and_petabyte_units(self):
    payload = '{"checkmark": "✅", "used": "512.00 B (50%)", "size": "1.00 PB"}'
    found = self._find([{"id": 7, "body": f"{RECORD_MARKER_C}\n{payload}", "updated_at": OLD_TIMESTAMP}])

    self.assertEqual(found, {("HOST", "C"): {"id": 7, "values": {"checkmark": "✅", "used": "512.00 B (50%)", "size": "1.00 PB"}}})

  def test_find_records_skips_unit_outside_the_contract(self):
    payload = '{"checkmark": "✅", "used": "50.00 GB (50%)", "size": "1.00 XB"}'
    with self.assertLogs(level="WARNING") as log:
      found = self._find([{"id": 7, "body": f"{RECORD_MARKER_C}\n{payload}", "updated_at": OLD_TIMESTAMP}])

    self.assertEqual(found, {})
    self.assertEqual(log.output, ["WARNING:root:Skipped invalid record HOST#C"])

  def test_find_records_skips_invalid_records_and_names_only_the_marker(self):
    valid = '{"checkmark": "✅", "used": "50.00 GB (50%)", "size": "100.00 GB"}'
    invalid_bodies = {
      "invalid json": "{not json",
      "extra key": '{"checkmark": "✅", "used": "50.00 GB (50%)", "size": "100.00 GB", "x": "y"}',
      "missing key": '{"checkmark": "✅", "used": "50.00 GB (50%)"}',
      "non-string value": '{"checkmark": "✅", "used": 50, "size": "100.00 GB"}',
      "bad checkmark": '{"checkmark": "OK", "used": "50.00 GB (50%)", "size": "100.00 GB"}',
      "bad used": '{"checkmark": "✅", "used": "lots", "size": "100.00 GB"}',
      "bad size": '{"checkmark": "✅", "used": "50.00 GB (50%)", "size": "100 GB (SSD)"}',
      "used ends with newline": '{"checkmark": "✅", "used": "50.00 GB (50%)\\n", "size": "100.00 GB"}',
      "size ends with newline": '{"checkmark": "✅", "used": "50.00 GB (50%)", "size": "100.00 GB\\n"}',
      "not an object": "[1, 2, 3]",
      "oversize": valid + " " * 1100,
    }
    for name, payload in invalid_bodies.items():
      with self.subTest(name):
        comments = [{"id": 7, "body": f"{RECORD_MARKER_C}\n{payload}", "updated_at": OLD_TIMESTAMP}]

        with self.assertLogs(level="WARNING") as log:
          found = self._find(comments)

        self.assertEqual(found, {})
        self.assertEqual(log.output, ["WARNING:root:Skipped invalid record HOST#C"])

  def test_find_records_skips_record_that_exhausts_the_json_parser_stack(self):
    comments = [{"id": 7, "body": f"{RECORD_MARKER_C}\n{'[' * 500}", "updated_at": OLD_TIMESTAMP}]

    with patch("calculate_storage.json.loads", side_effect=RecursionError("maximum recursion depth exceeded")):
      with self.assertLogs(level="WARNING") as log:
        found = self._find(comments)

    self.assertEqual(found, {})
    self.assertEqual(log.output, ["WARNING:root:Skipped invalid record HOST#C"])

  def test_find_records_picks_latest_updated_at_then_highest_id(self):
    def comment(comment_id, updated_at, used):
      body = f'{RECORD_MARKER_C}\n{{"checkmark": "✅", "used": "{used}", "size": "100.00 GB"}}'
      return {"id": comment_id, "body": body, "updated_at": updated_at}

    found = self._find([
      comment(9, "2026-01-01T00:00:01Z", "1.00 GB (1%)"),
      comment(3, "2026-01-01T00:00:02Z", "2.00 GB (2%)"),
      comment(5, "2026-01-01T00:00:02Z", "3.00 GB (3%)"),
      comment(8, "2026-01-01T00:00:00Z", "4.00 GB (4%)"),
    ])

    self.assertEqual(found[("HOST", "C")]["id"], 5)
    self.assertEqual(found[("HOST", "C")]["values"]["used"], "3.00 GB (3%)")

  def test_find_records_does_not_fall_back_to_older_valid_record_when_winner_is_invalid(self):
    comments = [
      {"id": 1, "body": RECORD_C, "updated_at": "2026-01-01T00:00:00Z"},
      {"id": 2, "body": f"{RECORD_MARKER_C}\n{{bad", "updated_at": "2026-01-01T00:00:01Z"},
    ]

    with self.assertLogs(level="WARNING"):
      found = self._find(comments)

    self.assertEqual(found, {})

  def test_find_records_ignores_lookalike_markers(self):
    payload = '{"checkmark": "✅", "used": "50.00 GB (50%)", "size": "100.00 GB"}'
    lookalikes = [
      "<!-- calculate-storage-record#HOST#D -->",
      "<!-- calculate-storage-record#OTHER#C -->",
      "<!-- calculate-storage-record#HOST#C --> extra",
      "text <!-- calculate-storage-record#HOST#C -->",
      "<!-- calculate-storage#HOST#C -->",
      "<!--calculate-storage-record#HOST#C-->",
    ]
    comments = [
      {"id": i, "body": f"{marker}\n{payload}", "updated_at": OLD_TIMESTAMP} for i, marker in enumerate(lookalikes, start=1)
    ]
    comments.append({"id": 99, "body": f"intro\n{RECORD_MARKER_C}\n{payload}", "updated_at": OLD_TIMESTAMP})

    self.assertEqual(self._find(comments), {})

MINE = "| ✅ | HOST | C | 50.00 GB (50%) | 100.00 GB (SSD) | <!-- calculate-storage#HOST#C -->"
OTHER_STALE = "| ✅ | OTHER | E | 20.00 GB (20%) | 100.00 GB (HDD) | <!-- calculate-storage#OTHER#E -->"
OTHER_HEALED = "| ✅ | OTHER | E | 80.00 GB (80%) | 100.00 GB (HDD) | <!-- calculate-storage#OTHER#E -->"
OTHER_RECORD = (
  "<!-- calculate-storage-record#OTHER#E -->\n"
  '{"checkmark": "✅", "used": "80.00 GB (80%)", "size": "100.00 GB"}'
)
ISSUE_FAILURE = "1 row(s) could not be confirmed in the Issue body after 3 attempts"

def other_comment(body=OTHER_RECORD):
  return {"id": 50, "body": body, "updated_at": OLD_TIMESTAMP}

def lose_body_patches(server, method, url):
  if method == "PATCH" and url == server.issue_url:
    return server._response(200, {"body": server.body})

class TestUpdateFlow(unittest.TestCase):
  def _update(self, server):
    usage = DiskUsage(total=100 * 1024**3, used=50 * 1024**3, free=50 * 1024**3, percent=50)
    with server.patched():
      issue = calculate_storage.GitHubIssue("test_repo", 1, "test_token")
      self.assertTrue(issue.update_storage_row("HOST", "C", usage))
      return issue, issue.update_issue_body()

  def test_single_host_run_writes_record_before_body_and_confirms_by_rereading(self):
    server = FakeIssueServer(ROW_C)

    issue, result = self._update(server)

    self.assertTrue(result)
    comments_url = f"{server.issue_url}/comments"
    self.assertEqual(
      [(r["method"], r["url"]) for r in server.requests],
      [
        ("GET", server.issue_url),
        ("GET", comments_url),
        ("POST", comments_url),
        ("GET", server.issue_url),
        ("GET", comments_url),
        ("PATCH", server.issue_url),
        ("GET", server.issue_url),
        ("GET", comments_url),
      ]
    )
    self.assertEqual(server.body, MINE)
    self.assertEqual(issue.dirty_rows, set())
    self.assertEqual(server.sleeps(), [])

  def test_rerun_with_matching_body_and_record_writes_nothing(self):
    server = FakeIssueServer(MINE, comments=[{"id": 7, "body": RECORD_C, "updated_at": OLD_TIMESTAMP}])

    _, result = self._update(server)

    self.assertTrue(result)
    self.assertEqual(server.comment_writes(), [])
    self.assertEqual(server.body_patches(), [])

  def test_other_hosts_row_is_healed_from_its_record_and_other_lines_are_kept(self):
    body = f"header\n\n{ROW_C}\nmiddle text\n{OTHER_STALE}\nfooter"
    server = FakeIssueServer(body, comments=[other_comment()])

    with self.assertLogs(level="INFO") as log:
      self._update(server)

    self.assertEqual(server.body_patches()[0]["json"]["body"], f"header\n\n{MINE}\nmiddle text\n{OTHER_HEALED}\nfooter")
    self.assertIn("INFO:root:Healed row OTHER#E", log.output)
    self.assertEqual(len(server.body_patches()), 1)

  def test_heal_preserves_crlf_line_endings(self):
    server = FakeIssueServer(f"header\r\n{ROW_C}\r\n{OTHER_STALE}\r\nfooter", comments=[other_comment()])

    self._update(server)

    self.assertEqual(server.body_patches()[0]["json"]["body"], f"header\r\n{MINE}\r\n{OTHER_HEALED}\r\nfooter")

  def test_crlf_body_with_matching_rows_needs_no_body_patch(self):
    server = FakeIssueServer(f"header\r\n{MINE}\r\nfooter", comments=[{"id": 7, "body": RECORD_C, "updated_at": OLD_TIMESTAMP}])

    _, result = self._update(server)

    self.assertTrue(result)
    self.assertEqual(server.body_patches(), [])

  def test_lost_body_patch_is_retried_until_it_sticks(self):
    server = FakeIssueServer(ROW_C)
    server.intercept = lambda s, method, url: lose_body_patches(s, method, url) if len(s.body_patches()) == 1 else None

    _, result = self._update(server)

    self.assertTrue(result)
    self.assertEqual(len(server.body_patches()), 2)
    self.assertEqual(server.body, MINE)

  def test_retry_waits_a_jittered_interval_between_body_writes_and_rereads_afterwards(self):
    server = FakeIssueServer(ROW_C)
    server.intercept = lambda s, method, url: lose_body_patches(s, method, url) if len(s.body_patches()) == 1 else None
    comments_url = f"{server.issue_url}/comments"

    self._update(server)

    first_write = next(i for i, r in enumerate(server.requests) if r["method"] == "PATCH" and r["url"] == server.issue_url)
    self.assertEqual(
      [(r["method"], r["url"]) for r in server.requests[first_write:]],
      [
        ("PATCH", server.issue_url),
        ("GET", server.issue_url),
        ("GET", comments_url),
        ("SLEEP", 0.75),
        ("GET", server.issue_url),
        ("GET", comments_url),
        ("PATCH", server.issue_url),
        ("GET", server.issue_url),
        ("GET", comments_url),
      ]
    )
    server.uniform.assert_called_once_with(0.5, 1.5)

  def test_retry_wait_grows_with_the_attempt_number(self):
    server = FakeIssueServer(ROW_C)
    server.intercept = lambda s, method, url: lose_body_patches(s, method, url) if len(s.body_patches()) <= 2 else None

    _, result = self._update(server)

    self.assertTrue(result)
    self.assertEqual(len(server.body_patches()), 3)
    self.assertEqual(server.sleeps(), [0.75, 1.5])

  def test_update_fails_after_the_extra_attempt_when_all_body_patches_are_lost(self):
    server = FakeIssueServer(ROW_C)
    server.intercept = lose_body_patches

    with self.assertRaises(calculate_storage.IssueUpdateError) as context:
      self._update(server)

    self.assertEqual(str(context.exception), ISSUE_FAILURE)
    self.assertEqual(len(server.body_patches()), 6)
    self.assertEqual(len(server.sent("GET", server.issue_url)), 13)
    self.assertEqual(server.sleeps(), [0.75, 1.5, 3.0, 0.75, 1.5])
    self.assertEqual(server.requests[-1]["method"], "GET")
    self.assertEqual(server.requests[-1]["url"], f"{server.issue_url}/comments")

  def test_extra_full_attempt_after_a_longer_wait_can_still_succeed(self):
    server = FakeIssueServer(ROW_C)
    server.intercept = lambda s, method, url: lose_body_patches(s, method, url) if len(s.body_patches()) <= 3 else None

    _, result = self._update(server)

    self.assertTrue(result)
    self.assertEqual(len(server.body_patches()), 4)
    self.assertEqual(server.sleeps(), [0.75, 1.5, 3.0])
    self.assertEqual(server.body, MINE)

  def test_a_failed_request_gets_the_extra_attempt_too(self):
    server = FakeIssueServer(ROW_C)

    def intercept(server, method, url):
      if method == "POST" and len(server.sent("POST")) == 1:
        raise calculate_storage.requests.exceptions.ConnectionError("secret detail")

    server.intercept = intercept

    with self.assertLogs(level="WARNING") as log:
      _, result = self._update(server)

    self.assertTrue(result)
    self.assertEqual(server.sleeps(), [3.0])
    self.assertEqual(server.body, MINE)
    self.assertEqual(log.output, ["WARNING:root:Issue update failed (GitHubRequestError), retrying once after a longer wait"])

  def test_mismatch_on_another_hosts_row_alone_does_not_fail_the_run(self):
    server = FakeIssueServer(f"{MINE}\n{OTHER_STALE}", comments=[{"id": 7, "body": RECORD_C, "updated_at": OLD_TIMESTAMP}, other_comment()])
    server.intercept = lose_body_patches

    _, result = self._update(server)

    self.assertTrue(result)
    self.assertEqual(len(server.body_patches()), 3)

  def test_own_row_without_a_valid_record_at_the_last_read_is_unconfirmed(self):
    server = FakeIssueServer(ROW_C)
    comments_url = f"{server.issue_url}/comments"
    server.intercept = lambda s, method, url: s._response(200, []) if method == "GET" and url == comments_url and len(s.sent("GET", url)) >= 2 else None

    with self.assertRaises(calculate_storage.IssueUpdateError) as context:
      self._update(server)

    self.assertEqual(str(context.exception), "1 row(s) could not be confirmed in the Issue body after 3 attempts")
    self.assertEqual(server.body_patches(), [])

  def test_invalid_record_leaves_the_other_hosts_row_unchanged(self):
    bad = other_comment("<!-- calculate-storage-record#OTHER#E -->\n{bad")
    server = FakeIssueServer(f"{MINE}\n{OTHER_STALE}", comments=[{"id": 7, "body": RECORD_C, "updated_at": OLD_TIMESTAMP}, bad])

    with self.assertLogs(level="WARNING") as log:
      _, result = self._update(server)

    self.assertTrue(result)
    self.assertEqual(server.body_patches(), [])
    self.assertIn("WARNING:root:Skipped invalid record OTHER#E", log.output)

  def test_record_without_a_body_row_does_not_add_a_row(self):
    ghost = other_comment("<!-- calculate-storage-record#GHOST#Z -->\n" + OTHER_RECORD.split("\n", 1)[1])
    server = FakeIssueServer(ROW_C, comments=[ghost])

    self._update(server)

    self.assertEqual(server.body, MINE)

  def test_dirty_row_missing_from_the_body_is_logged_and_does_not_fail(self):
    server = FakeIssueServer("no rows here", queued_bodies=[ROW_C])

    with self.assertLogs(level="WARNING") as log:
      _, result = self._update(server)

    self.assertTrue(result)
    self.assertEqual(server.body_patches(), [])
    self.assertEqual(log.output, ["WARNING:root:Row HOST#C was not found in the Issue body"])

  def test_unparsed_marker_rows_and_plain_lines_stay_byte_identical(self):
    malformed = "Malformed | with | incorrect | format <!-- calculate-storage#HOST#D -->"
    invalid_size = "| ✅ | HOST | E | 50% | Invalid Size Format | <!-- calculate-storage#HOST#E -->"
    body = f"  header  \n\n{ROW_C}\n{malformed}\n{invalid_size}\ntrailing \n"
    server = FakeIssueServer(body)

    self._update(server)

    self.assertEqual(server.body, f"  header  \n\n{MINE}\n{malformed}\n{invalid_size}\ntrailing \n")

  def test_record_post_failure_stops_before_any_body_patch(self):
    server = FakeIssueServer(ROW_C)

    def intercept(server, method, url):
      if method == "POST":
        raise calculate_storage.requests.exceptions.ConnectionError("secret detail")

    server.intercept = intercept

    with self.assertRaises(calculate_storage.GitHubRequestError) as context:
      self._update(server)

    self.assertEqual(str(context.exception), "POST request failed (ConnectionError)")
    self.assertEqual(server.body_patches(), [])
    self.assertEqual(len(server.sent("POST")), 2)
    self.assertEqual(server.sleeps(), [3.0])

  def _run_main(self, server):
    with patch.dict(os.environ, {"GITHUB_REPOSITORY": "test_repo"}), \
         patch('sys.argv', ["calculate_storage.py", "1"]), \
         patch('calculate_storage.setup_logging', return_value="unused.log"), \
         patch('calculate_storage.get_github_token', return_value="test_token"), \
         patch('calculate_storage.get_real_hostname', return_value="HOST"), \
         patch('calculate_storage.save_results'), \
         patch('calculate_storage.psutil.disk_usage', return_value=DiskUsage(total=100 * 1024**3, used=50 * 1024**3, free=50 * 1024**3, percent=50)), \
         server.patched(), \
         self.assertLogs(level="ERROR") as log:
      return calculate_storage.main(), log.output

  def test_main_returns_1_when_rows_cannot_be_confirmed(self):
    server = FakeIssueServer(ROW_C)
    server.intercept = lose_body_patches

    exit_status, output = self._run_main(server)

    self.assertEqual(exit_status, 1)
    self.assertEqual(output, [f"ERROR:root:Failed to confirm Issue update: {ISSUE_FAILURE}"])

  def test_main_returns_1_when_the_record_cannot_be_written(self):
    server = FakeIssueServer(ROW_C)

    def intercept(server, method, url):
      if method == "POST":
        raise calculate_storage.requests.exceptions.ConnectionError("secret detail")

    server.intercept = intercept

    exit_status, output = self._run_main(server)

    self.assertEqual(exit_status, 1)
    self.assertEqual(output, ["ERROR:root:GitHub API POST request failed (ConnectionError)"])
    self.assertEqual(server.body_patches(), [])

if __name__ == "__main__":
  unittest.main()
