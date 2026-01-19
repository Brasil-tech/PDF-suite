$WshShell = New-Object -comObject WScript.Shell
$Desktop = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $Desktop "PDF Suite Pro.lnk"
$Target = (Get-Item ".\iniciar_suite.bat").FullName
$WorkDir = (Get-Item ".").FullName
$IconPath = (Get-Item ".\SUITE (2).html").FullName

$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $Target
$Shortcut.WorkingDirectory = $WorkDir
$Shortcut.IconLocation = "$IconPath,0"
$Shortcut.Description = "Iniciar PDF Suite e Agentes"
$Shortcut.Save()

Write-Host "Atalho criado com sucesso na Area de Trabalho!"
