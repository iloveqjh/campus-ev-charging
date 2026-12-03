param([switch]$CheckOnly, [switch]$Delayed, [string]$MiniRoot)

$ErrorActionPreference = 'Stop'
$evPort = 8767
$evBase = "http://127.0.0.1:$evPort"
$demoDevice = if ($Delayed) { 'delayed' } else { 'instant' }
$demoDb = if ($Delayed) { '.data/campus-ev-wechat-delayed.sqlite3' } else { '.data/campus-ev-wechat.sqlite3' }
if (-not $MiniRoot) {
    $MiniRoot = Join-Path $PSScriptRoot '../campus-self-print/miniprogram'
}
$MiniRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($MiniRoot)

function Test-SessionRoute([string]$route) {
    # GET checks route registration. Only POST can issue a session.
    $response = $client.GetAsync("$evBase/api/mini/$route").GetAwaiter().GetResult()
    try {
        if (($response.Headers.Server -join ' ').Trim() -ne 'CampusEV') { return $false }
        if ([int]$response.StatusCode -ne 405) { return $false }
        $body = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
        return $body.error.code -eq 'method_not_allowed'
    } finally {
        $response.Dispose()
    }
}

function Get-ServiceState {
    $socket = [Net.Sockets.TcpClient]::new()
    try {
        $socket.Connect('127.0.0.1', $evPort)
    } catch [Net.Sockets.SocketException] {
        if ($_.Exception.GetBaseException().SocketErrorCode -eq 'ConnectionRefused') { return 'free' }
        throw
    } finally {
        $socket.Dispose()
    }
    try {
        if (Test-SessionRoute 'demo-session') {
            $response = $client.GetAsync("$evBase/api/admin/demo/device-event").GetAwaiter().GetResult()
            try {
                if ([int]$response.StatusCode -eq 405) { return 'delayed' }
                if ([int]$response.StatusCode -eq 404) { return 'instant' }
            } finally {
                $response.Dispose()
            }
        }
        if (Test-SessionRoute 'host-session') { return 'school' }
    } catch { return 'occupied' }
    return 'occupied'
}

try {
    $configPath = Join-Path $MiniRoot 'project.config.json'
    $chargePage = Join-Path $MiniRoot 'campus-ev/pages/charge/index.js'
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf) -or -not (Test-Path -LiteralPath $chargePage -PathType Leaf)) {
        throw "找不到带充电分包的微信工程：$MiniRoot。请将校园自助打印仓库检出到同级目录，或用 -MiniRoot 指定微信工程目录。"
    }
    Write-Host "微信开发者工具导入目录：$MiniRoot"
    Add-Type -AssemblyName System.Net.Http
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.UseProxy = $false
    $handler.AllowAutoRedirect = $false
    $client = [Net.Http.HttpClient]::new($handler)
    $client.Timeout = [TimeSpan]::FromSeconds(2)

    $state = Get-ServiceState
    if ($state -eq 'free' -and -not $CheckOnly) {
        if ($env:EV_MODE -and $env:EV_MODE -ne 'demo') {
            throw "当前终端设置了 EV_MODE=$env:EV_MODE。请在使用演示模式的终端启动。"
        }
        $python = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
        if (-not $python) { throw '未找到 Python，请安装 Python 并将 python 加入 PATH。' }
        $process = Start-Process -FilePath $python -ArgumentList @('run.py', '--port', "$evPort", '--db', $demoDb, '--demo-device', $demoDevice) -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            Start-Sleep -Milliseconds 200
            $state = Get-ServiceState
            if ($state -ne 'free' -or $process.HasExited) { break }
        }
        if ($state -eq $demoDevice -and -not $process.HasExited) {
            Write-Host "充电模拟服务已启动（进程 $($process.Id)）。"
        }
    }
    switch ($state) {
        { $_ -eq $demoDevice } { Write-Host "充电小程序接口可用：$evBase"; break }
        { $_ -in 'instant', 'delayed' } { throw "端口 $evPort 正运行另一种充电演示。请结束该演示后重试，或另选端口使用网页演示。" }
        'school' { throw "端口 $evPort 正运行学校模式。请在本机演示服务可使用 $evPort 后重试。" }
        'occupied' { throw "端口 $evPort 已被旧版充电服务或其他程序占用。请确认占用者并释放端口后重试。" }
        'free' { throw "端口 $evPort 尚无可用服务。若启动失败，请在充电目录执行 python run.py --port $evPort --db $demoDb --demo-device $demoDevice 查看原因。" }
    }
    if ($CheckOnly) { exit 0 }

    $cli = @(
        $env:WECHAT_DEVTOOLS_CLI
        "${env:ProgramFiles(x86)}\Tencent\微信web开发者工具\cli.bat"
        "$env:ProgramFiles\Tencent\微信web开发者工具\cli.bat"
    ) | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } | Select-Object -First 1
    if (-not $cli) { throw "未找到微信开发者工具命令行。请手动导入上面的目录，或在 WECHAT_DEVTOOLS_CLI 指定 cli.bat 的完整路径。" }
    & $cli open --project $MiniRoot
    if ($LASTEXITCODE -ne 0) { throw "微信开发者工具未打开项目。请手动导入上面的目录。" }
    Write-Host "普通编译后从小程序首页点「新能源充电」。如需直达枪口，使用自定义编译 campus-ev/pages/charge/index，参数 connector=A-01。"
    if ($Delayed) { Write-Host "打开运营工作台 $evBase/admin，在订单行分步模拟设备回执。" }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    if ($client) { $client.Dispose() }
}
