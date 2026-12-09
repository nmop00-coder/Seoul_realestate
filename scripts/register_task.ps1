# 30분마다 호가 수집기(직방)를 실행하는 Windows 작업 스케줄러 등록 (PowerShell, 일반 권한)
$root = Split-Path -Parent $PSScriptRoot
# pythonw.exe: 콘솔 창 없이 실행 (창을 닫아 수집이 끊기는 문제 방지)
$py   = Join-Path $root ".venv\Scripts\pythonw.exe"
$script = Join-Path $root "scripts\collect_asking_local.py"

$action  = New-ScheduledTaskAction -Execute $py -Argument "`"$script`" --push" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 30)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
            -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -AllowStartIfOnBatteries
Register-ScheduledTask -TaskName "SeoulRealestateAsking" -Action $action -Trigger $trigger `
            -Settings $settings -Force
Write-Host "등록 완료. 해제: Unregister-ScheduledTask -TaskName SeoulRealestateAsking -Confirm:`$false"
