# Required: git, python3, python3-venv
function Test-Command {
  param (
    [string]$command
  )
  if (-not (Get-Command $command -ErrorAction SilentlyContinue)) {
    # throw, not exit: under `irm | iex` the script runs in the caller's shell, so exit would close it, including on success
    throw "Please install $command"
  }
}

Test-Command git
Test-Command python3

# Destructive: removes all unused images, not only dangling ones
if (Get-Command docker -ErrorAction SilentlyContinue) {
  docker system prune -a -f
}

$userFolder = [System.Environment]::GetFolderPath('UserProfile')
$projectPath = Join-Path $userFolder "calculate-storage"

New-Item -ItemType Directory -Force -Path $projectPath | Out-Null
Set-Location -Path $projectPath -ErrorAction Stop
$env:CALCULATE_STORAGE_LOG_DIR = Join-Path $projectPath "logs"

# clone repository
if (-not (Test-Path "$projectPath\.git")) {
  git clone https://github.com/book000/calculate-storage.git .
  if ($LASTEXITCODE -ne 0) {
    throw "git clone failed (exit code $LASTEXITCODE)"
  }
}
else {
  git pull
  if ($LASTEXITCODE -ne 0) {
    throw "git pull failed (exit code $LASTEXITCODE)"
  }
}

# create venv and install requirements
if (-not (Test-Path "$projectPath\venv")) {
  python3 -m venv venv
  if ($LASTEXITCODE -ne 0) {
    throw "python3 -m venv failed (exit code $LASTEXITCODE)"
  }
}

.\venv\Scripts\pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) {
  throw "pip install failed (exit code $LASTEXITCODE)"
}

.\venv\Scripts\python calculate_storage.py $env:ISSUE_NUMBER
if ($LASTEXITCODE -ne 0) {
  throw "calculate_storage.py failed (exit code $LASTEXITCODE)"
}
