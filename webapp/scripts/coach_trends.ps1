<#
Writes and publishes a trend report on the friends site (scripts/coach_trends.py): what one player does across
their last 5 to 10 coached matches.

Usage:
  .\scripts\coach_trends.ps1 "Name#TAG"
  .\scripts\coach_trends.ps1 "Name#TAG" -Matches 8        # the 8 newest coached matches (5 to 10, default 5)
  .\scripts\coach_trends.ps1 "Name#TAG" -DryRun           # print the report, publish nothing
  .\scripts\coach_trends.ps1 "Name#TAG" -PromptOnly       # write the prompt and brief, call no model
  .\scripts\coach_trends.ps1 "A#1","B#2"                  # these players, one at a time
  .\scripts\coach_trends.ps1 "Name#TAG" -StorePayload <path>  # store a payload an earlier run wrote; no model call

Needs webapp/.env.remote (see scripts/with_friends_db.py) and the claude command on PATH.
#>
param(
    [Parameter(Mandatory = $true, Position = 0, ValueFromRemainingArguments = $true)][object[]]$Player,
    [int]$Matches = 5,
    [switch]$DryRun,
    [switch]$PromptOnly,
    [string]$StorePayload
)

$ErrorActionPreference = "Stop"
# Remaining arguments arrive as one array per form ("A","B" or "A" "B"); [string[]] would join a comma list into one name.
$Player = @($Player | ForEach-Object { $_ } | ForEach-Object { [string]$_ })
$webappRoot = Split-Path -Parent $PSScriptRoot
Set-Location $webappRoot
$python = Join-Path $webappRoot ".venv313\Scripts\python.exe"
$command = @("scripts\with_friends_db.py", "--expect-database", "valowithfriendsdb", "scripts\coach_trends.py") + $Player + @("--matches", "$Matches")
if ($DryRun) { $command += "--dry-run" }
if ($PromptOnly) { $command += "--prompt-only" }
if ($StorePayload) { $command += @("--store-payload", $StorePayload) }
& $python @command
exit $LASTEXITCODE
