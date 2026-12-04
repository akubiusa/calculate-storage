# calculate-storage

Uses a GitHub Issue as a dashboard for the disk usage of multiple machines. Run `calculate_storage.py` on each machine: it reads the Markdown table in the target Issue body, measures the drives registered for the current host with [psutil](https://github.com/giampaolo/psutil), and rewrites only those rows through the GitHub API.

## Requirements

- Python 3.10 or later (CI covers 3.10 to 3.13 and the latest 3.x on Ubuntu and Windows)
- Dependencies in `requirements.txt` (`psutil`, `requests`)
- A GitHub token that can read and edit the target Issue

## Setup

```bash
pip install -r requirements.txt
mkdir -p data
# write the token into the file with an editor, then restrict it
chmod 600 data/github_token.txt
```

The token is read from `data/github_token.txt` relative to the current working directory (not from an environment variable). `data/` and `results/` are git-ignored; never commit them.

## Issue format

Each managed row is a Markdown table row followed by an HTML comment marker that identifies the host and the drive:

```
| ✅ | hostname1 | C: | 1.20 TB (75.0%) | 1.60 TB (SSD) | <!-- calculate-storage#hostname1#C -->
```

- Row marker: `<!-- calculate-storage#<computer_name>#<drive> -->`. `computer_name` must equal the host name reported by the machine (`COMPUTERNAME` on Windows, falling back to `socket.gethostname()` when it is unset or empty; `os.uname()[1]` elsewhere). `drive` is passed as is to `psutil.disk_usage()`, so it can differ from the displayed drive column (for example marker `C` with display `C:`, or a mount point such as `/`).
- Table part: `| mark | computer | drive | used | size (type) |`. The size column must look like `1.60 TB (SSD)` (a size in `B`, `KB`, `MB`, `GB`, `TB` or `PB` followed by the drive type in parentheses).
- Rows without a marker are kept unchanged. A marker row whose table part does not split into 7 `|`-separated parts or whose size column does not match the format above is not parsed, so it is never updated, but it is kept unchanged when the body is rewritten. Keep the format exact for the row to be updated.
- Add the rows yourself; the tool never creates new ones. After an update the mark is 🔴 when usage is above 90%, otherwise ✅.

### Record comments

Hosts overwrite the whole Issue body, so concurrent runs can revert each other's rows. To make that repairable, every managed row also has one record comment on the Issue, written and edited only by the host named in the row marker:

```
<!-- calculate-storage-record#hostname1#C -->
{"checkmark": "✅", "used": "1.20 TB (75.0%)", "size": "1.60 TB"}
```

- A run writes the records of its own rows before it touches the body, and any run of any host rewrites a body row whose mark, used or size differs from its record. No host acts as an aggregator.
- Only comments whose first line equals the exact marker line and whose `author_association` is `OWNER`, `MEMBER`, `COLLABORATOR` or `CONTRIBUTOR` count, a record never adds a row, and a record is applied only if it passes strict validation (known keys, value patterns, at most 1 KB). Invalid records are skipped with a warning.
- If several comments carry the same marker, the one with the latest update time (then the highest id) is used and edited.
- The token needs permission to create and edit Issue comments. Record comments appear in the Issue timeline, and creating them notifies subscribers.
- A row edited by hand in the Issue body is reverted to its record on the next run. Edit or delete the record comment instead.
- Rollout: upgrade all hosts together. A host that wrote records and is then run with an older version writes body values newer than its last record, and the next upgraded run overwrites them with the stale record. Rows of hosts that never wrote a record are never healed.
- Rollback: revert the code on all hosts. The leftover record comments are inert and can be deleted by hand.

## Usage

```bash
python calculate_storage.py <ISSUE_NUMBER>
```

| Variable | Default | Meaning |
|---|---|---|
| `GITHUB_REPOSITORY` | `book000/book000` | `owner/repo` that holds the Issue |
| `CALCULATE_STORAGE_LOG_DIR` | Unix: `/opt/calculate-storage/logs`, Windows: `%USERPROFILE%\calculate-storage\logs` | Log directory (created if missing) |

The log directory must be writable: with the default on Unix you need write access to `/opt/calculate-storage/logs`, so set `CALCULATE_STORAGE_LOG_DIR` when running as a normal user.

### Output

- Issue: the successfully measured rows are first saved as record comments (see "Record comments"), then the Issue body is reconciled with `PATCH /repos/{repo}/issues/{number}`. Each round fetches the body and the comments, rewrites every managed row whose mark, used or size differs from its record, and writes the body again. An attempt succeeds once a fresh read shows all of its own rows matching their records, and it makes at most 3 body writes.
- Retry waits: each retry waits a base time of 0.5 s multiplied by the attempt number (0.5 s, then 1.0 s) and by a random factor between 0.5 and 1.5, so machines that start at the same time do not retry in lockstep. There is no wait before the first attempt, and the run reads again after each wait before it writes.
- The last update of a run gets one more full attempt after a wait with a base of 2.0 s (0.5 s x 4) and the same random factor, before it is declared failed. The single body update of this tool is that last update, so a failed request or unconfirmed rows are retried once in this way.
- Residual race: GitHub offers no conditional update of an Issue body, so a write from another host can still land after the last read and revert a row. The next run of any host repairs it from the records, so the table converges but is not guaranteed to be correct at every instant.
- Log: `YYYY-MM-DD.log` in the log directory (DEBUG level; the console shows INFO and above).
- Results: `results/<hostname>_<YYYYMMDD>.txt` in the working directory, one JSON object per line (JSON Lines despite the `.txt` extension) with `drive`, `used`, `total`, `percent`, `used_size`, `total_size` and `update_result`.

If the host has no rows in the Issue, the tool logs a warning and exits with status 1 without writing. A drive for which `psutil.disk_usage()` fails is logged and skipped.

Exit status: the tool exits with 0 when the update flow completes, and with status 1 when the Issue number is missing or invalid, when the host has no rows in the Issue, when a GitHub request still fails at the transport level (for example a timeout) after the extra attempt, or when its own rows still do not match their records after the extra attempt. A row that is no longer in the Issue body is logged as a warning and does not fail the run.

A failure to reflect a row is always reported separately from the tool's main result. update-softwares never lets it stop the upgrade and posts a separate "Failed to reflect the Issue row" comment. calculate-storage has no other work to protect, so its exit status 1 is the failure signal.

## Deployment scripts

`calculate-storage.sh` (Linux/Unix, run as root) and `calculate-storage.ps1` (Windows PowerShell) clone or update this repository (`/opt/calculate-storage` or `%USERPROFILE%\calculate-storage`), create a virtual environment, install the requirements, and run the tool. Both read the Issue number from the `ISSUE_NUMBER` environment variable and expect `data/github_token.txt` inside that directory.

```bash
sudo ISSUE_NUMBER=123 bash calculate-storage.sh
```

```powershell
$env:ISSUE_NUMBER = "123"; .\calculate-storage.ps1
```

Warning: both scripts run `docker system prune -a -f` when `docker` is available, which removes all unused Docker images, stopped containers, unused networks and build cache on the host before collecting disk usage. The shell script also creates `/opt/calculate-storage` with mode 755 (owner-writable only; keep the token file readable by its owner only, e.g. `chmod 600 data/github_token.txt`), offers to install a missing `git` or `python3` through `apt`/`yum` after asking for confirmation, and installs `python3-venv` through `apt` without asking when `ensurepip` is unavailable.

## Development

```bash
python -m unittest discover -s . -p "test_*.py"
```

The tests mock GitHub and psutil and need no network or token. Python files use 2-space indentation (see `.editorconfig`). See `AGENTS.md` for contributor and agent guidance.

## License

This project is licensed under the [MIT License](LICENSE).
