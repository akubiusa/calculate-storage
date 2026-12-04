import datetime
import json
import random
import re
import sys
import os
import socket
import time
import psutil
import requests
import logging

GITHUB_REQUEST_TIMEOUT = (5, 30)
MAX_UPDATE_ATTEMPTS = 3
RETRY_BASE_WAIT_SECONDS = 0.5
RETRY_JITTER_RANGE = (0.5, 1.5)
TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR")
COMMENTS_PER_PAGE = 100
RECORD_MAX_BYTES = 1024
RECORD_CHECKMARKS = ("✅", "🔴")
SIZE_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")
SIZE_UNIT_PATTERN = "(?:" + "|".join(SIZE_UNITS) + ")"
RECORD_USED_REGEX = re.compile(rf"^[0-9.]+ {SIZE_UNIT_PATTERN} \([0-9.]+%\)$")
RECORD_SIZE_REGEX = re.compile(rf"^[0-9.]+ {SIZE_UNIT_PATTERN}$")
RECORD_KEYS = {"checkmark", "used", "size"}

class IssueUpdateError(Exception):
  pass

class GitHubRequestError(requests.exceptions.RequestException):
  def __init__(self, method, error):
    self.method = method
    self.error_type = type(error).__name__
    super().__init__(f"{method} request failed ({self.error_type})")

def _get_default_log_dir():
  if os.name == "nt":
    user_profile = os.environ.get("USERPROFILE", os.path.expanduser("~"))
    return os.path.join(user_profile, "calculate-storage", "logs")
  return "/opt/calculate-storage/logs"

def _find_handler(root_logger, name):
  for handler in root_logger.handlers:
    if getattr(handler, "name", None) == name:
      return handler
  return None


def setup_logging():
  log_dir = os.environ.get("CALCULATE_STORAGE_LOG_DIR", _get_default_log_dir())
  try:
    os.makedirs(log_dir, exist_ok=True)
  except OSError as e:
    raise OSError(f"Failed to create log directory: {log_dir}: {e}") from e
  log_filename = datetime.date.today().strftime("%Y-%m-%d.log")
  log_path = os.path.join(log_dir, log_filename)
  log_path_abs = os.path.abspath(log_path)

  root_logger = logging.getLogger()
  file_handler = _find_handler(root_logger, "calculate-storage-file")
  stream_handler = _find_handler(root_logger, "calculate-storage-stream")

  if (
    file_handler
    and stream_handler
    and getattr(file_handler, "baseFilename", None) == log_path_abs
  ):
    return log_path
  if file_handler and getattr(file_handler, "baseFilename", None) == log_path_abs:
    if not stream_handler:
      for handler in list(root_logger.handlers):
        if (
          isinstance(handler, logging.StreamHandler)
          and handler is not file_handler
          and not isinstance(handler, logging.FileHandler)
        ):
          root_logger.removeHandler(handler)
          handler.close()
    formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    stream_handler = logging.StreamHandler()
    stream_handler.name = "calculate-storage-stream"
    stream_handler.setLevel(logging.INFO)
    stream_handler.setFormatter(formatter)
    root_logger.addHandler(stream_handler)
    return log_path

  if file_handler:
    root_logger.removeHandler(file_handler)
    file_handler.close()
  if stream_handler:
    root_logger.removeHandler(stream_handler)
    stream_handler.close()

  root_logger.setLevel(logging.DEBUG)
  formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")

  try:
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
  except OSError as e:
    raise OSError(f"Failed to create log file: {log_path}: {e}") from e
  file_handler.name = "calculate-storage-file"
  file_handler.setLevel(logging.DEBUG)
  file_handler.setFormatter(formatter)

  stream_handler = logging.StreamHandler()
  stream_handler.name = "calculate-storage-stream"
  stream_handler.setLevel(logging.INFO)
  stream_handler.setFormatter(formatter)

  root_logger.addHandler(file_handler)
  root_logger.addHandler(stream_handler)

  return log_path

class GitHubIssue:
  body = None
  storage_rows = None

  row_regex = re.compile(r"(?P<markdown>.*) <!-- calculate-storage#(?P<computer_name>.+)#(?P<drive>.+) -->")
  # Matches the size and drive type column, e.g. "1.90 TB (HDD)"
  size_regex = re.compile(rf"^(?P<size>[0-9.]+ {SIZE_UNIT_PATTERN}) \((?P<drive_type>.+)\)$")

  def __init__(self, repo_name, issue_number, github_token):
    self.repo_name = repo_name
    self.issue_number = issue_number
    self.github_token = github_token

    self.body = self.__get_issue_body()
    self.storage_rows = self.__get_storage_rows()
    self.dirty_rows = set()

  def update_storage_row(self, computer_name, drive, usage):
    used_size = self.get_human_readable_size(usage.used)
    used_percent = usage.percent
    total_size = self.get_human_readable_size(usage.total)

    checkmark = "🔴" if used_percent > 90 else "✅"

    logging.info(f"{checkmark} {drive}: {used_size} / {total_size} ({used_percent}%)")

    for storage_row in self.storage_rows:
      if storage_row["computer_name"] == computer_name and storage_row["drive"] == drive:
        storage_row["markdown"]["checkmark"] = checkmark
        storage_row["markdown"]["used"] = f"{used_size} ({used_percent}%)"
        storage_row["markdown"]["size"] = total_size

        self.dirty_rows.add((computer_name, drive))
        return True

    return False

  def get_computer_drives(self, computer_name):
    computer_drives = []
    for storage_row in self.storage_rows:
      if storage_row["computer_name"] == computer_name:
        computer_drives.append(storage_row["drive"])
    return computer_drives

  def update_issue_body(self):
    try:
      return self.__reconcile_issue_body()
    except Exception as e:
      logging.warning(f"Issue update failed ({type(e).__name__}), retrying once after a longer wait")
    time.sleep(self.__jittered(RETRY_BASE_WAIT_SECONDS * (MAX_UPDATE_ATTEMPTS + 1)))
    return self.__reconcile_issue_body()

  @staticmethod
  def __jittered(seconds):
    return seconds * random.uniform(*RETRY_JITTER_RANGE)

  def __reconcile_issue_body(self):
    self.__upsert_records()

    patches = 0
    waited = False
    while True:
      self.body = self.__get_issue_body()
      lines = self.body.split("\n")
      parsed = [self.__parse_row_line(line) for line in lines]
      keys = {(row["computer_name"], row["drive"]) for row in parsed if row is not None}
      records = self.__find_records(self.__list_comments(), keys)

      rewrites = {}
      for index, row in enumerate(parsed):
        if row is None:
          continue
        record = records.get((row["computer_name"], row["drive"]))
        if record is not None and self.__record_values(row["markdown"]) != record["values"]:
          rewrites[index] = self.__rewrite_row_line(lines[index], row, record["values"])

      out_of_sync = {(parsed[index]["computer_name"], parsed[index]["drive"]) for index in rewrites}
      unconfirmed = {key for key in self.dirty_rows if key in keys and (key not in records or key in out_of_sync)}
      if not rewrites or patches == MAX_UPDATE_ATTEMPTS:
        break
      if patches > 0 and not waited:
        # Re-read after the wait: a write built from a pre-wait read would reopen the collision window.
        time.sleep(self.__jittered(RETRY_BASE_WAIT_SECONDS * patches))
        waited = True
        continue

      for index in rewrites:
        key = (parsed[index]["computer_name"], parsed[index]["drive"])
        if key not in self.dirty_rows:
          logging.info(f"Healed row {key[0]}#{key[1]}")
      new_body = "\n".join(rewrites.get(index, line) for index, line in enumerate(lines))
      self.__send("PATCH", self.__issue_url(), 200, "Failed to update issue body", json={"body": new_body})
      self.body = new_body
      patches += 1
      waited = False

    if unconfirmed:
      raise IssueUpdateError(f"{len(unconfirmed)} row(s) could not be confirmed in the Issue body after {MAX_UPDATE_ATTEMPTS} attempts")

    for computer_name, drive in sorted(self.dirty_rows - keys):
      logging.warning(f"Row {computer_name}#{drive} was not found in the Issue body")
    self.dirty_rows.clear()
    return True

  @staticmethod
  def __rewrite_row_line(line, row, values):
    markdown = row["markdown"]
    return (
      f"| {values['checkmark']} | {markdown['computer_name']} | {markdown['drive']} | {values['used']} | "
      f"{values['size']} ({markdown['drive_type']}) | "
      f"<!-- calculate-storage#{row['computer_name']}#{row['drive']} -->"
      + ("\r" if line.endswith("\r") else "")
    )

  def __get_issue_body(self):
    response = self.__send("GET", self.__issue_url(), 200, "Failed to get issue body")
    return response.json()["body"]

  def __issue_url(self):
    return f"https://api.github.com/repos/{self.repo_name}/issues/{self.issue_number}"

  def __send(self, method, url, expected_status, failure_message, **kwargs):
    send = getattr(requests, method.lower())
    try:
      response = send(
        url,
        headers={"Authorization": f"token {self.github_token}"},
        timeout=GITHUB_REQUEST_TIMEOUT,
        **kwargs
      )
    except requests.exceptions.RequestException as e:
      raise GitHubRequestError(method, e) from e
    if response.status_code != expected_status:
      raise Exception(f"{failure_message}: {response.text}")
    return response

  def __list_comments(self):
    comments = []
    page = 1
    while True:
      response = self.__send(
        "GET",
        f"{self.__issue_url()}/comments",
        200,
        "Failed to list issue comments",
        params={"per_page": COMMENTS_PER_PAGE, "page": page}
      )
      items = response.json()
      comments.extend(
        {"id": item["id"], "body": item["body"], "updated_at": item["updated_at"], "author_association": item.get("author_association")}
        for item in items
        if type(item["id"]) is int
      )
      if len(items) < COMMENTS_PER_PAGE:
        return comments
      page += 1

  @staticmethod
  def __record_marker_line(computer_name, drive):
    return f"<!-- calculate-storage-record#{computer_name}#{drive} -->"

  @staticmethod
  def __record_values(markdown):
    return {"checkmark": markdown["checkmark"], "used": markdown["used"], "size": markdown["size"]}

  @staticmethod
  def __parse_record(body):
    if len(body.encode("utf-8")) > RECORD_MAX_BYTES:
      return None
    parts = body.split("\n", 1)
    if len(parts) != 2:
      return None
    try:
      values = json.loads(parts[1])
    except (ValueError, RecursionError):
      return None
    if not isinstance(values, dict) or set(values) != RECORD_KEYS:
      return None
    if not all(isinstance(value, str) for value in values.values()):
      return None
    if (
      values["checkmark"] not in RECORD_CHECKMARKS
      or RECORD_USED_REGEX.fullmatch(values["used"]) is None
      or RECORD_SIZE_REGEX.fullmatch(values["size"]) is None
    ):
      return None
    return values

  def __winning_comments(self, comments, keys):
    winners = {}
    for key in keys:
      marker_line = self.__record_marker_line(*key)
      matching = [
        c for c in comments
        if c["author_association"] in TRUSTED_ASSOCIATIONS and c["body"].split("\n", 1)[0].rstrip("\r") == marker_line
      ]
      if matching:
        winners[key] = max(matching, key=lambda c: (c["updated_at"], c["id"]))
    return winners

  def __find_records(self, comments, keys):
    records = {}
    for key, winner in self.__winning_comments(comments, keys).items():
      values = self.__parse_record(winner["body"])
      if values is None:
        logging.warning(f"Skipped invalid record {key[0]}#{key[1]}")
        continue
      records[key] = {"id": winner["id"], "values": values}
    return records

  def __upsert_records(self):
    markdowns = {(row["computer_name"], row["drive"]): row["markdown"] for row in self.storage_rows}
    keys = sorted(key for key in self.dirty_rows if key in markdowns)
    if not keys:
      return

    winners = self.__winning_comments(self.__list_comments(), keys)
    for key in keys:
      values = self.__record_values(markdowns[key])
      winner = winners.get(key)
      if winner is not None and self.__parse_record(winner["body"]) == values:
        continue

      body = self.__record_marker_line(*key) + "\n" + json.dumps(values, ensure_ascii=False)
      if winner is None:
        self.__send("POST", f"{self.__issue_url()}/comments", 201, "Failed to create issue comment", json={"body": body})
      else:
        self.__send(
          "PATCH",
          f"https://api.github.com/repos/{self.repo_name}/issues/comments/{winner['id']}",
          200,
          "Failed to update issue comment",
          json={"body": body}
        )
      logging.info(f"Updated record {key[0]}#{key[1]}")

  def __get_storage_rows(self):
    rows = (self.__parse_row_line(line) for line in self.body.split("\n"))
    return [row for row in rows if row is not None]

  def __parse_row_line(self, line):
    m = self.row_regex.match(line)
    if m is None:
      return None

    # Split the table part on "|"; a valid row yields 7 parts (empty edges + 5 columns)
    markdown = m.group("markdown")
    split_markdown = markdown.split("|")
    if len(split_markdown) != 7:
      return None
    match_size = self.size_regex.match(split_markdown[5].strip())
    if match_size is None:
      return None

    return {
      "markdown": {
        "checkmark": split_markdown[1].strip(),
        "computer_name": split_markdown[2].strip(),
        "drive": split_markdown[3].strip(),
        "used": split_markdown[4].strip(),
        "size": match_size.group("size"),
        "drive_type": match_size.group("drive_type")
      },
      "computer_name": m.group("computer_name"),
      "drive": m.group("drive")
    }

  def get_human_readable_size(self, size):
    unit = 0
    while size >= 1024 and unit < len(SIZE_UNITS) - 1:
      size /= 1024
      unit += 1
    return f'{size:.2f} {SIZE_UNITS[unit]}'

def is_valid_issue_number(issue_number):
  if issue_number is None:
    return False

  if not issue_number.isdigit():
    return False

  return True

def get_real_hostname():
  if os.name == 'nt':
    return os.environ.get('COMPUTERNAME') or socket.gethostname()
  else:
    return os.uname()[1]

def get_github_token():
  if not os.path.exists("data/github_token.txt"):
    raise Exception("Please create data/github_token.txt")

  with open("data/github_token.txt", "r", encoding="utf-8") as f:
    return f.read().strip()

def save_results(hostname, results):
  date = datetime.datetime.now().strftime('%Y%m%d')
  path = f"results/{hostname}_{date}.txt"
  try:
    if not os.path.exists("results"):
      os.makedirs("results")
  except OSError as e:
    logging.error(f"Failed to create results directory: {e}")
    raise

  with open(path, "w", encoding="utf-8") as f:
    for result in results:
      f.write(json.dumps(result, ensure_ascii=False) + "\n")

def main():
  log_path = setup_logging()
  logging.info(f"Logging to {log_path}")

  repo_name = "book000/book000"
  if os.environ.get("GITHUB_REPOSITORY") is not None:
    repo_name = os.environ["GITHUB_REPOSITORY"]

  issue_number = sys.argv[1] if len(sys.argv) > 1 else None
  if issue_number is None:
    logging.error("Please input issue number")
    return 1
  if not is_valid_issue_number(issue_number):
    logging.error("Invalid issue number")
    return 1

  logging.info(f"Issue number: {issue_number}")

  github_token = get_github_token()

  try:
    github_issue = GitHubIssue(repo_name, issue_number, github_token)
  except GitHubRequestError as e:
    logging.error(f"GitHub API {e.method} request failed ({e.error_type})")
    return 1

  hostname = get_real_hostname()
  drives = github_issue.get_computer_drives(hostname)
  if len(drives) == 0:
    logging.warning(f"No drives found ({hostname})")
    return 1

  results = []
  for drive in drives:
    try:
      usage = psutil.disk_usage(drive)
    except OSError as e:
      logging.error(f"Failed to get disk usage for {drive}: {e}")
      continue

    update_result = github_issue.update_storage_row(hostname, drive, usage)
    if not update_result:
      logging.error(f"Failed to update {drive}")

    results.append({
      "drive": drive,
      "used": usage.used,
      "total": usage.total,
      "percent": usage.percent,
      "used_size": github_issue.get_human_readable_size(usage.used),
      "total_size": github_issue.get_human_readable_size(usage.total),
      "update_result": update_result
    })

  save_results(hostname, results)

  logging.info("Update issue body")
  try:
    github_issue.update_issue_body()
  except GitHubRequestError as e:
    logging.error(f"GitHub API {e.method} request failed ({e.error_type})")
    return 1
  except IssueUpdateError as e:
    logging.error(f"Failed to confirm Issue update: {e}")
    return 1
  return 0

if __name__ == "__main__":
  sys.exit(main())
