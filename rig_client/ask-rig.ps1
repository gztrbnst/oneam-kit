<#
.SYNOPSIS
Drop-in PowerShell wrapper for `oneam rig ask`, parameter-compatible with legacy ask-local-llm.ps1.
#>
param(
    [string]$Prompt = '',
    [string]$PromptFile = '',
    [string]$InputFile = '',
    [string]$SystemPrompt = '',
    [string]$OutFile = '',
    [ValidateSet('interactive', 'background')]
    [string]$Lane = 'interactive',
    [ValidateSet('', 'none', 'low', 'medium', 'high')]
    [string]$ReasoningEffort = '',
    [int]$MaxTokens = 0,
    [double]$TimeoutMinutes = 3,
    [Nullable[double]]$Temperature = $null,
    [string]$Model = '',
    [string]$BaseUrl = '',
    [string]$EnvFile = '',
    [int]$RetryOnLength = 0,
    [switch]$Json,
    [ValidateSet('summary', 'extract', 'interactive', 'review')]
    [string]$TaskProfile
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

$repoRoot = Split-Path -Parent $PSScriptRoot
$oneamBin = Join-Path (Join-Path $repoRoot 'bin') 'oneam'

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { $python = Get-Command python3 -ErrorAction SilentlyContinue }
if (-not $python) { throw 'Python 3 not found in PATH' }

$cliArgs = @('-X', 'utf8', $oneamBin, 'rig', 'ask', '--lane', $Lane)
if ($TaskProfile) { $cliArgs += @('--profile', $TaskProfile) }
if ($PSBoundParameters.ContainsKey('MaxTokens')) { $cliArgs += @('--max-tokens', "$MaxTokens") }
$timeoutSec = [math]::Max(1, [int][math]::Round($TimeoutMinutes * 60))
$cliArgs += @('--timeout', "$timeoutSec")

if ($Prompt) { $cliArgs += @('--prompt', $Prompt) }
if ($PromptFile) { $cliArgs += @('--prompt-file', $PromptFile) }
if ($InputFile) { $cliArgs += @('--input-file', $InputFile) }
if ($SystemPrompt) { $cliArgs += @('--system', $SystemPrompt) }
if ($OutFile) { $cliArgs += @('--out-file', $OutFile) }
if ($ReasoningEffort) { $cliArgs += @('--reasoning-effort', $ReasoningEffort) }
if ($null -ne $Temperature) { $cliArgs += @('--temperature', "$Temperature") }
if ($Model) { $cliArgs += @('--model', $Model) }
if ($BaseUrl) { $cliArgs += @('--base-url', $BaseUrl) }
if ($EnvFile) { $cliArgs += @('--env-file', $EnvFile) }
if ($RetryOnLength -gt 0) { $cliArgs += @('--retry-on-length', "$RetryOnLength") }
if ($Json) { $cliArgs += '--json' }

& $python.Source @cliArgs
exit $LASTEXITCODE
