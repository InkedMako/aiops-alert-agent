<#
Windows 等价入口（Makefile 里的路径是 POSIX 风格，Windows 用这个脚本）。

用法：
    powershell -ExecutionPolicy Bypass -File make.ps1 up
    powershell -ExecutionPolicy Bypass -File make.ps1 test
    powershell -ExecutionPolicy Bypass -File make.ps1 eval
    powershell -ExecutionPolicy Bypass -File make.ps1 report
    powershell -ExecutionPolicy Bypass -File make.ps1 all      # up + test
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet('help', 'venv', 'up', 'down', 'ps', 'logs', 'initdb', 'check', 'reap', 'test', 'eval', 'report', 'all')]
    [string]$Task = 'help'
)

$ErrorActionPreference = 'Stop'
# 本机用户环境里残留过损坏的 PYTHONHOME（指向已删除的 miniconda3），会打断解释器启动
$env:PYTHONHOME = ''
$env:PYTHONPATH = ''

$Py = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$Compose = Join-Path $PSScriptRoot 'docker-compose.yml'

function Invoke-Step($name, $block) {
    Write-Host "==> $name" -ForegroundColor Cyan
    & $block
    if ($LASTEXITCODE -ne 0 -and $null -ne $LASTEXITCODE) { throw "$name failed (exit $LASTEXITCODE)" }
}

switch ($Task) {
    'help' {
        @'
make.ps1 venv    创建虚拟环境并安装依赖
make.ps1 up      启动 Postgres(pgvector) + Redis
make.ps1 down    停止并移除容器（保留数据卷）
make.ps1 ps      查看容器状态
make.ps1 initdb  建表（扩展 + 14 张表 + 索引）
make.ps1 check   Postgres/Redis 连通性与 pgvector 自检
make.ps1 reap    回收卡住的僵尸工单（默认 900s 未推进；scripts\reap.py --dry-run 只列不改）
make.ps1 test    单元测试
make.ps1 eval    场景跑批
make.ps1 report  生成评测报告
make.ps1 all     up + test
'@
    }
    'venv' {
        if (-not (Test-Path $Py)) { & python -m venv (Join-Path $PSScriptRoot '.venv') }
        Invoke-Step 'pip upgrade' { & $Py -m pip install -U pip --disable-pip-version-check -q }
        Invoke-Step 'install deps' { & $Py -m pip install -e "$PSScriptRoot[dev]" --disable-pip-version-check }
    }
    'up' {
        Invoke-Step 'docker compose up' { docker compose -f $Compose up -d }
        & docker compose -f $Compose ps
    }
    'down' { Invoke-Step 'docker compose down' { docker compose -f $Compose down } }
    'ps' { & docker compose -f $Compose ps }
    'logs' { & docker compose -f $Compose logs -f --tail=100 }
    'initdb' { Invoke-Step 'init db' { & $Py (Join-Path $PSScriptRoot 'scripts\init_db.py') } }
    'check' { Invoke-Step 'check pg/redis' { & $Py (Join-Path $PSScriptRoot 'scripts\check_pg.py') } }
    'reap' { Invoke-Step 'reap stale incidents' { & $Py (Join-Path $PSScriptRoot 'scripts\reap.py') } }
    'test' { Invoke-Step 'pytest tests' { & $Py -m pytest tests -q } }
    'eval' { Invoke-Step 'pytest eval' { & $Py -m pytest eval -q } }
    'report' { Invoke-Step 'report' { & $Py -m eval.report --out (Join-Path $PSScriptRoot 'report\report.md') } }
    'all' {
        & $PSCommandPath up
        & $PSCommandPath test
    }
}
