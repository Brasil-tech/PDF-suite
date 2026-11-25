$ErrorActionPreference = "Stop"
$SuiteRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$WshShell = New-Object -ComObject WScript.Shell
$Desktop = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $Desktop "PDF Suite Pro.lnk"
$Target = Join-Path $SuiteRoot "iniciar_suite.bat"

$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $Target
$Shortcut.WorkingDirectory = $SuiteRoot
$Shortcut.IconLocation = "$env:SystemRoot\System32\shell32.dll,71"
$Shortcut.Description = "Iniciar PDF Suite Pro (100% Local)"
$Shortcut.Save()

Write-Host "Atalho 'PDF Suite Pro' criado com sucesso na Area de Trabalho!"
