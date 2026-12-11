<#
.SYNOPSIS
Sync Win-Pilot source code and Antigravity plugin configuration to ~/.gemini/config/plugins/win-pilot.
.PARAMETER IndexUrl
Optional PyPI mirror URL used when creating or repairing the virtual environment.
#>

param(
    [string]$IndexUrl = "https://pypi.tuna.tsinghua.edu.cn/simple",
    [switch]$SkipVerify
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$TargetRoot = Join-Path $env:USERPROFILE ".gemini\config\plugins\win-pilot"
$VenvDir = Join-Path $TargetRoot ".venv"
$PythonExe = Join-Path $VenvDir "Scripts\python.exe"
$ServerPy = Join-Path $TargetRoot "src\server.py"

function Invoke-Checked {
    param([scriptblock]$Command, [string]$Description)
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw "$Description failed with exit code $LASTEXITCODE."
    }
}

function Test-VenvReady {
    param([string]$ExePath)
    if (-not (Test-Path $ExePath)) {
        return $false
    }
    $probe = @'
import importlib.metadata as md
import re
import sys

assert sys.version_info >= (3, 11)
from mcp.server.mcpserver import MCPServer
import comtypes

def ver_tuple(pkg):
    parts = [int(x) for x in re.findall(r"\d+", md.version(pkg))[:3]]
    return tuple(parts + [0] * (3 - len(parts)))

assert ver_tuple("mcp") >= (2, 0, 0)
assert ver_tuple("comtypes") >= (1, 4, 0)
'@
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $probe | & $ExePath -B - 2>$null
        return ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

Write-Host "Syncing Win-Pilot to: $TargetRoot"
New-Item -ItemType Directory -Force -Path `
    (Join-Path $TargetRoot "src"), `
    (Join-Path $TargetRoot "rules"), `
    (Join-Path $TargetRoot "skills\win-pilot") | Out-Null

# 1. Ensure virtual environment meets Python >= 3.11 and dependency constraints before deploying.
if (-not (Test-VenvReady -ExePath $PythonExe)) {
    Write-Host "Creating or repairing .venv via $IndexUrl ..."
    $pyOk = $false
    if (Test-Path $PythonExe) {
        $prevPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & $PythonExe -B -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
            $pyOk = ($LASTEXITCODE -eq 0)
        } finally {
            $ErrorActionPreference = $prevPref
        }
        if (-not $pyOk) {
            Remove-Item -Path $VenvDir -Recurse -Force
        }
    }

    if (Get-Command uv -ErrorAction SilentlyContinue) {
        if (-not (Test-Path $PythonExe)) {
            Invoke-Checked { uv venv --python 3.11 $VenvDir } "uv venv"
        }
        Invoke-Checked { uv pip install --python $PythonExe -i $IndexUrl "mcp>=2.0.0" "comtypes>=1.4.0" } "uv pip install"
    } else {
        if (-not (Test-Path $PythonExe)) {
            Invoke-Checked { python -m venv $VenvDir } "python -m venv"
        }
        $PipExe = Join-Path $VenvDir "Scripts\pip.exe"
        Invoke-Checked { & $PipExe install -i $IndexUrl "mcp>=2.0.0" "comtypes>=1.4.0" } "pip install"
    }

    if (-not (Test-VenvReady -ExePath $PythonExe)) {
        throw "Virtual environment validation failed after installation."
    }
}

# 2. Copy source and plugin assets and write UTF-8 (no BOM) MCP config.
Copy-Item (Join-Path $RepoRoot "src\desktop.py") (Join-Path $TargetRoot "src\desktop.py") -Force
Copy-Item (Join-Path $RepoRoot "src\obsidian.py") (Join-Path $TargetRoot "src\obsidian.py") -Force
Copy-Item (Join-Path $RepoRoot "src\server.py") (Join-Path $TargetRoot "src\server.py") -Force

Copy-Item (Join-Path $RepoRoot "plugin\plugin.json") (Join-Path $TargetRoot "plugin.json") -Force
Copy-Item (Join-Path $RepoRoot "plugin\rules\win-pilot.md") (Join-Path $TargetRoot "rules\win-pilot.md") -Force
Copy-Item (Join-Path $RepoRoot "plugin\skills\win-pilot\SKILL.md") (Join-Path $TargetRoot "skills\win-pilot\SKILL.md") -Force

$McpConfig = @{
    mcpServers = @{
        "win-pilot" = @{
            command = $PythonExe
            args = @($ServerPy)
        }
    }
} | ConvertTo-Json -Depth 4

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText((Join-Path $TargetRoot "mcp_config.json"), ($McpConfig + "`n"), $Utf8NoBom)

# 3. Verify both repository checks and the actual deployed target server entrypoint.
if (-not $SkipVerify) {
    Write-Host "Running repository verification..."
    Invoke-Checked { & $PythonExe -B (Join-Path $RepoRoot "scripts\verify.py") } "verify.py"

    Write-Host "Verifying deployed plugin entrypoint ($ServerPy)..."
    $deployedCheck = @'
import json, subprocess, sys
proc = subprocess.Popen(
    [sys.argv[1], "-B", sys.argv[2]],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, encoding="utf-8",
)
try:
    proc.stdin.write(json.dumps({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"sync-check","version":"1.0"}}}) + "\n")
    proc.stdin.flush()
    resp = json.loads(proc.stdout.readline())
    assert "result" in resp, resp
    proc.stdin.write(json.dumps({"jsonrpc":"2.0","method":"notifications/initialized"}) + "\n")
    proc.stdin.write(json.dumps({"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}) + "\n")
    proc.stdin.flush()
    tools = json.loads(proc.stdout.readline())["result"]["tools"]
    assert len(tools) == 11, len(tools)
    print(f"Deployed plugin MCP check: OK ({len(tools)} tools)")
finally:
    proc.kill()
    proc.wait(timeout=5)
'@
    Invoke-Checked { $deployedCheck | & $PythonExe -B - $PythonExe $ServerPy } "deployed plugin MCP check"
}

Write-Host "Done. Reload win-pilot in Antigravity Customizations (or start a new turn) to pick up changes."
