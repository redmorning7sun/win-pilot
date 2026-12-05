<#
.SYNOPSIS
Sync win-pilot source code and plugin metadata to Antigravity's local plugins directory.
#>

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$TargetRoot = Join-Path $env:USERPROFILE ".gemini\config\plugins\win-pilot"
$VenvDir = Join-Path $TargetRoot ".venv"
$PythonExe = Join-Path $VenvDir "Scripts\python.exe"
$ServerPy = Join-Path $TargetRoot "src\server.py"

Write-Host "Syncing Win-Pilot to: $TargetRoot"
New-Item -ItemType Directory -Force -Path (Join-Path $TargetRoot "src"), (Join-Path $TargetRoot "rules"), (Join-Path $TargetRoot "skills\win-pilot") | Out-Null

Copy-Item (Join-Path $RepoRoot "src\desktop.py") (Join-Path $TargetRoot "src\desktop.py") -Force
Copy-Item (Join-Path $RepoRoot "src\obsidian.py") (Join-Path $TargetRoot "src\obsidian.py") -Force
Copy-Item (Join-Path $RepoRoot "src\server.py") (Join-Path $TargetRoot "src\server.py") -Force

Copy-Item (Join-Path $RepoRoot "plugin\plugin.json") (Join-Path $TargetRoot "plugin.json") -Force
Copy-Item (Join-Path $RepoRoot "plugin\rules\win-pilot.md") (Join-Path $TargetRoot "rules\win-pilot.md") -Force
Copy-Item (Join-Path $RepoRoot "plugin\skills\win-pilot\SKILL.md") (Join-Path $TargetRoot "skills\win-pilot\SKILL.md") -Force

if (-not (Test-Path $PythonExe)) {
    Write-Host "Creating .venv and installing dependencies via Tsinghua TUNA mirror..."
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        uv venv $VenvDir
        uv pip install --python $PythonExe -i https://pypi.tuna.tsinghua.edu.cn/simple mcp comtypes
    } else {
        python -m venv $VenvDir
        & (Join-Path $VenvDir "Scripts\pip.exe") install -i https://pypi.tuna.tsinghua.edu.cn/simple mcp comtypes
    }
}

$McpConfig = @{
    mcpServers = @{
        "win-pilot" = @{
            command = $PythonExe
            args = @($ServerPy)
        }
    }
} | ConvertTo-Json -Depth 4

Set-Content -Path (Join-Path $TargetRoot "mcp_config.json") -Value $McpConfig -Encoding UTF8
Write-Host "Done. Reload win-pilot in Antigravity Customizations (or start a new turn) to pick up changes."
