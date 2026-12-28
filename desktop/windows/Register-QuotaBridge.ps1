param([string]$ExtensionId,[switch]$Unregister)
$ErrorActionPreference='Stop'
$key='HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.cove.quota_bridge'
$manifest=Join-Path $PSScriptRoot 'QuotaBridgeHost.json'
function Assert-CoveLocalPath([string]$Path){
 if((Test-Path -LiteralPath $Path) -and ((Get-Item -LiteralPath $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)){
  throw 'Use an ordinary local folder without links or cloud placeholders for this bridge.'
 }
}
Assert-CoveLocalPath $manifest
$existing=if(Test-Path -LiteralPath $key){(Get-Item -LiteralPath $key).GetValue('')}else{''}
if($existing -and $existing -ne $manifest){throw 'A different bridge is already registered. Review and unregister it from its original folder first.'}
if($Unregister){
 if(!$existing){Write-Host 'No registration in this registry view. Check the installation folder and Chrome architecture.';return}
 $app=Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Cove Desktop'
 $folder=Join-Path $app 'QuotaBridge'
 $snapshot=Join-Path $folder 'snapshot.json'
 Assert-CoveLocalPath $app
 Assert-CoveLocalPath $folder
 Assert-CoveLocalPath $snapshot
 if($existing -eq $manifest){Remove-Item -LiteralPath $key -ErrorAction Stop}
 if(Test-Path -LiteralPath $manifest){Remove-Item -LiteralPath $manifest}
 if(Test-Path -LiteralPath $snapshot){Remove-Item -LiteralPath $snapshot}
 Write-Host 'Local bridge unregistered. Disable desktop sharing in Chrome Companion settings.';exit
}
if($ExtensionId -cnotmatch '\A[a-p]{32}\z'){throw 'Provide the exact installed Chrome extension ID from chrome://extensions.'}
$hostExe=Join-Path $PSScriptRoot 'CoveQuotaBridge.exe';if(!(Test-Path -LiteralPath $hostExe)){throw 'Extract the verified release files together first.'}
Assert-CoveLocalPath $hostExe
if(Test-Path -LiteralPath $manifest){$old=Get-Content -LiteralPath $manifest -Raw|ConvertFrom-Json;if(@($old.allowed_origins).Count -ne 1 -or $old.allowed_origins[0] -cne "chrome-extension://$ExtensionId/"){throw 'Existing registration is for another extension ID. Unregister it first.'}}
$obj=@{name='com.cove.quota_bridge';description='Cove Desktop read-only local quota snapshots';path=$hostExe;type='stdio';allowed_origins=@("chrome-extension://$ExtensionId/")}
[IO.File]::WriteAllText($manifest,($obj|ConvertTo-Json -Compress),[Text.UTF8Encoding]::new($false))
New-Item -Path $key -Force|Out-Null;Set-Item -LiteralPath $key -Value $manifest
if((Get-Item -LiteralPath $key).GetValue('') -ne $manifest){throw 'Unable to verify registry path.'}
Write-Host 'Registered for this Windows user and exact Chrome extension only. Enable desktop sharing in Companion settings separately.'
