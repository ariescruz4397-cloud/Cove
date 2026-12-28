param([switch]$FetchSdk,[switch]$Test,[switch]$BridgeQA)
if($BridgeQA){$Test=$true}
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
if($Test){$flags=@('/target:exe','/define:QA'); $extra=@("$PSScriptRoot\Tests.cs","$PSScriptRoot\LocalTests.cs")}
Invoke-CoveCompiler @flags "/win32icon:$root\Cove.ico" "/win32manifest:$PSScriptRoot\Cove.manifest" "/out:$out\Cove.exe" /r:System.Drawing.dll /r:System.Windows.Forms.dll /r:System.Web.Extensions.dll "/resource:$PSScriptRoot\QuotaPanel.js,CoveQuotaPanel.js" "/r:$out\$core" "/r:$out\$forms" "$PSScriptRoot\Cove.cs" "$PSScriptRoot\LocalActions.cs" "$PSScriptRoot\LocalProject.cs" "$PSScriptRoot\LocalCheck.cs" "$PSScriptRoot\Policy.cs" "$PSScriptRoot\QuotaData.cs" @extra
if($Test){
    Invoke-CoveCompiler /target:exe /define:QA /r:System.Web.Extensions.dll "/out:$out\QuotaBridgeFixture.exe" "$PSScriptRoot\QuotaBridgeHost.cs" "$PSScriptRoot\QuotaData.cs"
    Invoke-CoveCompiler /target:exe /r:System.Web.Extensions.dll "/out:$out\QuotaDataTests.exe" "$PSScriptRoot\QuotaDataTests.cs" "$PSScriptRoot\QuotaData.cs"
    & "$out\QuotaDataTests.exe"
    if($LASTEXITCODE){throw 'Quota bridge QA failed'}
    if($BridgeQA){
        & node "$PSScriptRoot\BridgeFixture.cjs" $out
        if($LASTEXITCODE){throw 'Browser to native QA failed'}
        $env:COVE_QUOTA_QA_FIXTURE=Join-Path $out 'fixture.json'
    }else{$env:COVE_QUOTA_QA_FIXTURE=$null}
    $temp=Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Temp'
    $area=Join-Path $temp ('Cove-Junction-'+[guid]::NewGuid().ToString('N'))
    $target=Join-Path $area 'target'
    $link=Join-Path $area 'link'
    $file=Join-Path $target 'index.html'
    [void][IO.Directory]::CreateDirectory($target)
    try{
        [IO.File]::WriteAllText($file,'synthetic')
        New-Item -ItemType Junction -Path $link -Target $target|Out-Null
        $env:COVE_TEST_JUNCTION=$link
        & "$out\Cove.exe"
        if($LASTEXITCODE){throw 'Cove QA failed'}
    }finally{
        $env:COVE_TEST_JUNCTION=$null
        if([IO.Directory]::Exists($link)){[IO.Directory]::Delete($link)}
        [IO.File]::Delete($file)
        [IO.Directory]::Delete($target)
        [IO.Directory]::Delete($area)
    }
} else {
    Invoke-CoveCompiler /target:exe /r:System.Web.Extensions.dll "/out:$out\CoveQuotaBridge.exe" "$PSScriptRoot\QuotaBridgeHost.cs" "$PSScriptRoot\QuotaData.cs"
    Copy-Item -LiteralPath "$PSScriptRoot\Register-QuotaBridge.ps1" -Destination $out
    $release=Join-Path $root 'Cove-windows-x64.zip'
    $files=@('Cove.exe',$core,$forms,'WebView2Loader.dll','LICENSE.txt','NOTICE.txt','CoveQuotaBridge.exe','Register-QuotaBridge.ps1') | ForEach-Object { Join-Path $out $_ }
    Compress-Archive -LiteralPath $files -DestinationPath $release -Force
    Get-FileHash -LiteralPath "$out\Cove.exe",$release | Format-List Path,Hash
}
