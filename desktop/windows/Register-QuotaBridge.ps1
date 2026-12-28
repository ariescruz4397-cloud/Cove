param([string]$ExtensionId,[switch]$Unregister)
$ErrorActionPreference='Stop'
$key='HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.cove.quota_bridge'
$manifest=Join-Path $PSScriptRoot 'QuotaBridgeHost.json'
$existing=if(Test-Path -LiteralPath $key){(Get-Item -LiteralPath $key).GetValue('')}else{''}
if($existing -and $existing -ne $manifest){throw 'A different bridge is already registered. Review and unregister it from its original folder first.'}
if($Unregister){
 if($existing -eq $manifest){Remove-Item -LiteralPath $key}
 if(Test-Path -LiteralPath $manifest){Remove-Item -LiteralPath $manifest}
 $snapshot=Join-Path $env:LOCALAPPDATA 'Cove Desktop\QuotaBridge\snapshot.json';if(Test-Path -LiteralPath $snapshot){Remove-Item -LiteralPath $snapshot}
 Write-Host 'Local bridge unregistered. Disable desktop sharing in Chrome Companion settings.';exit
}
if($ExtensionId -cnotmatch '^[a-p]{32}$'){throw 'Provide the exact installed Chrome extension ID from chrome://extensions.'}
$hostExe=Join-Path $PSScriptRoot 'CoveQuotaBridge.exe';if(!(Test-Path -LiteralPath $hostExe)){throw 'Extract the verified release files together first.'}
if($existing){$old=Get-Content -LiteralPath $manifest -Raw|ConvertFrom-Json;if(@($old.allowed_origins).Count -ne 1 -or $old.allowed_origins[0] -ne "chrome-extension://$ExtensionId/"){throw 'Existing registration is for another extension ID. Unregister it first.'}}
$obj=@{name='com.cove.quota_bridge';description='Cove Desktop read-only local quota snapshots';path=$hostExe;type='stdio';allowed_origins=@("chrome-extension://$ExtensionId/")}
[IO.File]::WriteAllText($manifest,($obj|ConvertTo-Json -Compress),[Text.UTF8Encoding]::new($false))
New-Item -Path $key -Force|Out-Null;Set-Item -LiteralPath $key -Value $manifest
Write-Host 'Registered for this Windows user and exact Chrome extension only. Enable desktop sharing in Companion settings separately.'
