# Registers a Windows Task Scheduler task that runs youtube_digest.py every time YOU LOG IN to Windows,
# 5 minutes after the login.
#
# Run it once, from the folder that holds youtube_digest.py and the venv folder:
#   powershell -ExecutionPolicy Bypass -File .\schedule_windows.ps1
#
# Test it right away (no need to wait for tomorrow):
#   Start-ScheduledTask -TaskName "YouTube Digest"
#   Get-Content .\digest.log -Tail 30
#
# Remove it:
#   Unregister-ScheduledTask -TaskName "YouTube Digest" -Confirm:$false

$ErrorActionPreference = 'Stop'

$TaskName   = 'YouTube Digest'
$DelayAfterLogon = 'PT5M'          # ISO 8601 duration: 5 minutes. Use PT10M for ten, PT30S for thirty seconds.
$ExtraArgs  = ''                   # empty = never delete anything. Add '--delete-old' to let the script delete earlier days' playlists

$Here   = $PSScriptRoot
$Python = Join-Path $Here 'venv\Scripts\pythonw.exe'   # pythonw = no black console window
$Script = Join-Path $Here 'youtube_digest.py'
$Token  = Join-Path $Here 'token.json'

if (-not (Test-Path $Python)) { throw "Cannot find $Python. Create the virtual environment first: python -m venv venv ; venv\Scripts\pip install -r requirements.txt tzdata" }
if (-not (Test-Path $Script)) { throw "Cannot find $Script. Run this script from the folder that contains youtube_digest.py." }
if (-not (Test-Path $Token))  { Write-Warning "token.json not found yet. Run  venv\Scripts\python youtube_digest.py --auth  once before the first scheduled run." }

$arguments = "`"$Script`""
if ($ExtraArgs) { $arguments += " $ExtraArgs" }

$user    = "$env:USERDOMAIN\$env:USERNAME"
$action  = New-ScheduledTaskAction -Execute $Python -Argument $arguments -WorkingDirectory $Here
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
try { $trigger.Delay = $DelayAfterLogon }
catch { Write-Warning "Could not set the delay on the trigger ($($_.Exception.Message)). The task will still be created; set the delay by hand afterwards (see the end of this output)." }

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Description 'Sorts new YouTube uploads from subscriptions into TEMP playlists' -Force | Out-Null

# Read it back so a silent problem shows up now instead of tomorrow morning.
$saved = Get-ScheduledTask -TaskName $TaskName
$savedDelay = $saved.Triggers[0].Delay
if ($savedDelay -ne $DelayAfterLogon) {
    Write-Warning "The delay was not saved (the task shows '$savedDelay'). Without it the script runs the moment you log in. Fix: open Task Scheduler, double-click '$TaskName', Triggers tab, Edit, tick 'Delay task for' and pick 5 minutes."
}

Write-Host ""
Write-Host "Task '$TaskName' registered."
Write-Host "  Runs:    $Python $arguments"
Write-Host "  When:    $DelayAfterLogon after $user logs in to Windows"
Write-Host "  Log:     $(Join-Path $Here 'digest.log')"
Write-Host ""
Write-Host "Try it now:  Start-ScheduledTask -TaskName '$TaskName'   then   Get-Content .\digest.log -Tail 30"
