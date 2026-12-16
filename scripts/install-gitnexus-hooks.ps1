$ErrorActionPreference = "Stop"

$runner = Join-Path $env:USERPROFILE ".codex/gitnexus/run.cjs"
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) {
    throw "GitNexus runner not found at $runner."
}

git config --get core.hooksPath | Out-Null
if ($LASTEXITCODE -eq 0) {
    throw "A custom core.hooksPath is configured. Install the refresh in that hook setup manually."
}

$hooksDirectory = git rev-parse --path-format=absolute --git-path hooks
if ($LASTEXITCODE -ne 0 -or (git rev-parse --is-bare-repository) -ne "false") {
    throw "Run this script inside a Git working tree."
}

$hookBody = @'
#!/bin/sh
# skill-harness: GitNexus freshness hook
[ "$GITNEXUS_REFRESH" = "0" ] && exit 0
[ -f "$USERPROFILE/.codex/gitnexus/run.cjs" ] || {
    echo "GitNexus refresh skipped: local launcher is missing." >&2
    exit 0
}
node "$USERPROFILE/.codex/gitnexus/run.cjs" analyze --index-only ||
    echo "GitNexus refresh failed. Run the local launcher with analyze --index-only." >&2
'@
$hookBody = $hookBody.Replace("\r\n", [string][char]10) + [char]10

$hookNames = "post-commit", "post-merge", "post-checkout", "post-rewrite"
foreach ($hookName in $hookNames) {
    $hookPath = Join-Path $hooksDirectory $hookName
    if ((Test-Path -LiteralPath $hookPath) -and
        [IO.File]::ReadAllText($hookPath) -ne $hookBody) {
        throw "Existing $hookName hook found at $hookPath. Compose GitNexus refresh into it manually."
    }
}

New-Item -ItemType Directory -Path $hooksDirectory -Force | Out-Null
foreach ($hookName in $hookNames) {
    $hookPath = Join-Path $hooksDirectory $hookName
    if (-not (Test-Path -LiteralPath $hookPath)) {
        [IO.File]::WriteAllText($hookPath, $hookBody)
    }
}
