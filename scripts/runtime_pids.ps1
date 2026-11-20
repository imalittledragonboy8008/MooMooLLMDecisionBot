# Live moomoo-bot runtime processes, one per line, stable format:
#     <pid><TAB><commandline>
#
# Single command for manual stop/close-out jobs (no hardcoded, stale PIDs):
#     powershell -NoProfile -ExecutionPolicy Bypass -File scripts/runtime_pids.ps1
#     ... | ForEach-Object { Stop-Process -Id (($_ -split "`t")[0]) }
#
# Match rule: the literal ARGUMENT PAIR `-m moomoo_bot.runtime` in the command
# line (whitespace separated), never a free-text `-like '*-m moomoo_bot.runtime*'`.
# Shell hosts are excluded and so is this script's own $PID, so a wrapper that
# merely quotes the needle (Task Scheduler, a one-liner, this PowerShell) can
# never self-match. Read-only: it inspects Win32_Process and prints.
$ErrorActionPreference = 'Stop'

$pattern = '(^|[\s"])-m\s+moomoo_bot\.runtime([\s"]|$)'
$shellHosts = '^(powershell|pwsh|cmd|conhost|bash|sh|wsl)(\.exe)?$'

Get-CimInstance Win32_Process |
    Where-Object {
        $_.ProcessId -ne $PID -and
        $_.CommandLine -and
        $_.Name -notmatch $shellHosts -and
        $_.CommandLine -match $pattern
    } |
    # [char]9 is a real TAB; a single-quoted '`t' would print a literal backtick-t.
    ForEach-Object { '{0}{1}{2}' -f $_.ProcessId, [char]9, $_.CommandLine }
