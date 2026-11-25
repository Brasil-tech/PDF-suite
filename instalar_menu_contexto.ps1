<#
.SYNOPSIS
    Instala ou remove o menu de contexto (botao direito) do PDF Suite Pro v5.0 no Windows Explorer.
    Nao requer privilegios de administrador (usa apenas HKCU:\Software\Classes).

.EXAMPLE
    .\instalar_menu_contexto.ps1
    Instala o submenu "PDF Suite Pro v5.0" em arquivos .pdf e o atalho ZIP em pastas.

.EXAMPLE
    .\instalar_menu_contexto.ps1 -Desinstalar
    Remove completamente todas as entradas criadas no Registro do usuario atual.
#>

param(
    [switch]$Desinstalar
)

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BatPath   = Join-Path $ScriptDir 'iniciar_suite.bat'

$PdfMenuRoot = 'HKCU:\Software\Classes\SystemFileAssociations\.pdf\shell\PDFSuitePro'
$DirMenuRoot = 'HKCU:\Software\Classes\Directory\shell\PDFSuiteProZip'

if ($Desinstalar) {
    Write-Host 'Removendo atalhos do PDF Suite Pro do menu de contexto do Windows...' -ForegroundColor Yellow
    if (Test-Path $PdfMenuRoot) {
        Remove-Item -Path $PdfMenuRoot -Recurse -Force
    }
    if (Test-Path $DirMenuRoot) {
        Remove-Item -Path $DirMenuRoot -Recurse -Force
    }
    Write-Host '[OK] Menu de contexto removido com sucesso!' -ForegroundColor Green
    exit 0
}

if (-not (Test-Path $BatPath)) {
    Write-Error "Arquivo iniciar_suite.bat nao encontrado em: $BatPath"
    exit 1
}

function Set-ContextSubItem {
    param(
        [string]$ParentShellKey,
        [string]$SubKeyName,
        [string]$Label,
        [string]$ToolRoute,
        [string]$Icon = 'shell32.dll,71'
    )
    $itemKey = Join-Path $ParentShellKey $SubKeyName
    $cmdKey  = Join-Path $itemKey 'command'
    New-Item -Path $cmdKey -Force | Out-Null
    Set-ItemProperty -Path $itemKey -Name 'MUIVerb' -Value $Label
    Set-ItemProperty -Path $itemKey -Name 'Icon' -Value $Icon

    if ([string]::IsNullOrWhiteSpace($ToolRoute)) {
        $cmdLine = "cmd.exe /c `"`"$BatPath`"`""
    } else {
        $cmdLine = "cmd.exe /c `"`"$BatPath`" $ToolRoute`""
    }
    Set-ItemProperty -Path $cmdKey -Name '(Default)' -Value $cmdLine
}

Write-Host '============================================================' -ForegroundColor Cyan
Write-Host '  INSTALADOR DE MENU DE CONTEXTO - PDF SUITE PRO v5.0'        -ForegroundColor Cyan
Write-Host '============================================================' -ForegroundColor Cyan

# 1. Submenu em cascata para arquivos .PDF
if (Test-Path $PdfMenuRoot) {
    Remove-Item -Path $PdfMenuRoot -Recurse -Force
}
$PdfSubShell = Join-Path $PdfMenuRoot 'shell'
New-Item -Path $PdfSubShell -Force | Out-Null
Set-ItemProperty -Path $PdfMenuRoot -Name 'MUIVerb' -Value 'PDF Suite Pro v5.0'
Set-ItemProperty -Path $PdfMenuRoot -Name 'SubCommands' -Value ''
Set-ItemProperty -Path $PdfMenuRoot -Name 'Icon' -Value 'shell32.dll,71'

Set-ContextSubItem -ParentShellKey $PdfSubShell -SubKeyName '01_central'  -Label 'Abrir Central PDF Suite Pro'       -ToolRoute ''                   -Icon 'shell32.dll,71'
Set-ContextSubItem -ParentShellKey $PdfSubShell -SubKeyName '02_compress' -Label 'Comprimir PDF Pro'                 -ToolRoute 'tools/compress.html' -Icon 'shell32.dll,71'
Set-ContextSubItem -ParentShellKey $PdfSubShell -SubKeyName '03_lgpd'     -Label 'Auto-Tarja LGPD'                   -ToolRoute 'tools/lgpd.html'     -Icon 'shell32.dll,48'
Set-ContextSubItem -ParentShellKey $PdfSubShell -SubKeyName '04_compare'  -Label 'Comparar 2 PDFs'                   -ToolRoute 'tools/compare.html'  -Icon 'shell32.dll,23'
Set-ContextSubItem -ParentShellKey $PdfSubShell -SubKeyName '05_pipeline' -Label 'Receitas de Automacao (Pipeline)'  -ToolRoute 'tools/pipeline.html' -Icon 'shell32.dll,77'
Set-ContextSubItem -ParentShellKey $PdfSubShell -SubKeyName '06_zip'      -Label 'Compactar em ZIP Pro'              -ToolRoute 'tools/zip.html'      -Icon 'shell32.dll,4'

# 2. Atalho direto em pastas para abrir o ZIP Pastas & PDFs Pro
if (Test-Path $DirMenuRoot) {
    Remove-Item -Path $DirMenuRoot -Recurse -Force
}
$DirCmdKey = Join-Path $DirMenuRoot 'command'
New-Item -Path $DirCmdKey -Force | Out-Null
Set-ItemProperty -Path $DirMenuRoot -Name 'MUIVerb' -Value 'Compactar Pasta no PDF Suite Pro (ZIP)'
Set-ItemProperty -Path $DirMenuRoot -Name 'Icon' -Value 'shell32.dll,4'
Set-ItemProperty -Path $DirCmdKey -Name '(Default)' -Value "cmd.exe /c `"`"$BatPath`" tools/zip.html`""

Write-Host ''
Write-Host '[OK] Atalhos instalados com sucesso (sem necessidade de Administrador)!' -ForegroundColor Green
Write-Host '  - Clique com o botao direito em qualquer arquivo .PDF -> PDF Suite Pro v5.0'
Write-Host '  - Clique com o botao direito em qualquer pasta -> Compactar Pasta no PDF Suite Pro (ZIP)'
Write-Host '  - No Windows 11: clique em "Mostrar mais opcoes" (ou Shift + Botao Direito).'
Write-Host ''
Write-Host 'Para remover a qualquer momento, execute:' -ForegroundColor Gray
Write-Host '  .\instalar_menu_contexto.ps1 -Desinstalar' -ForegroundColor Gray
