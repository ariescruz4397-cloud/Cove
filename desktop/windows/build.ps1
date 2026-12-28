param([switch]$FetchSdk,[switch]$Test)
$ErrorActionPreference='Stop'
$root=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../qa-private'))
$zip=Join-Path $root WebView2.zip
$hash='D035807B2AABA871E8C014759626F566E96934E6CE6F0587056EE81D5228C373'
New-Item -ItemType Directory -Path $root -Force | Out-Null
if($FetchSdk -and !(Test-Path -LiteralPath $zip)){
    Invoke-WebRequest -UseBasicParsing -Uri 'https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/1.0.3405.78/microsoft.web.webview2.1.0.3405.78.nupkg' -OutFile $zip
}
if((Get-FileHash -LiteralPath $zip).Hash -ne $hash){ throw 'WebView2 SDK missing or checksum mismatch' }
$sdk=Join-Path $root ('sdk-'+[guid]::NewGuid().ToString('N'))
Expand-Archive -LiteralPath $zip -DestinationPath $sdk
$folder=if($Test){'test-client'}else{'Cove'}
$out=Join-Path $root $folder
New-Item -ItemType Directory -Force -Path $out | Out-Null
$csc=Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
function Invoke-CoveCompiler {
    & $csc /nologo /optimize+ /platform:x64 /utf8output /codepage:65001 @args
    if($LASTEXITCODE){throw 'Compilation failed'}
}
Invoke-CoveCompiler /r:System.Drawing.dll "/out:$root\Mark.exe" "$PSScriptRoot\Icon.cs"
& "$root\Mark.exe" "$root\Cove.ico"
if($LASTEXITCODE){throw 'Icon creation failed'}
$core='Microsoft.Web.WebView2.Core.dll'
$forms='Microsoft.Web.WebView2.WinForms.dll'
Copy-Item "$sdk/lib/net462/$core","$sdk/lib/net462/$forms","$sdk/runtimes/win-x64/native/WebView2Loader.dll","$sdk/LICENSE.txt","$sdk/NOTICE.txt" -Destination $out
$extra=@()
$flags=@('/target:winexe')
if($Test){$flags=@('/target:exe','/define:QA'); $extra=@("$PSScriptRoot\Tests.cs")}
Invoke-CoveCompiler @flags "/win32icon:$root\Cove.ico" "/win32manifest:$PSScriptRoot\Cove.manifest" "/out:$out\Cove.exe" /r:System.Drawing.dll /r:System.Windows.Forms.dll "/r:$out\$core" "/r:$out\$forms" "$PSScriptRoot\Cove.cs" "$PSScriptRoot\Policy.cs" @extra
if($Test){
    & "$out\Cove.exe"
    if($LASTEXITCODE){throw 'Cove QA failed'}
} else {
    $release=Join-Path $root 'Cove-windows-x64.zip'
    $files=@('Cove.exe',$core,$forms,'WebView2Loader.dll','LICENSE.txt','NOTICE.txt') | ForEach-Object { Join-Path $out $_ }
    Compress-Archive -LiteralPath $files -DestinationPath $release -Force
    Get-FileHash -LiteralPath "$out\Cove.exe",$release | Format-List Path,Hash
}
