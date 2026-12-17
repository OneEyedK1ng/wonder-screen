@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$devs = Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match 'VID_87AD&PID_70DB' }; " ^
  "if (-not $devs) { Write-Host 'Display 87AD:70DB not found'; pause; exit 1 }; " ^
  "$ids = ($devs | ForEach-Object { '\"' + $_.InstanceId + '\"' }) -join ','; " ^
  "$cmd = 'foreach ($id in @(' + $ids + ')) { pnputil /restart-device $id }'; " ^
  "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile','-Command',$cmd; " ^
  "try { Invoke-RestMethod 'http://127.0.0.1:8742/api/reconnect' -Method Post -TimeoutSec 3 | Out-Null } catch {}"
