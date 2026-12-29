# Creates "Elhagry ERP" on the current user's Desktop, pointing at this copy of the project.
#   powershell -ExecutionPolicy Bypass -File scripts\create_desktop_shortcut.ps1
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$target = Join-Path $root 'Elhagry System.bat'
$icon = Join-Path $root 'elhagry.ico'
if (-not (Test-Path -LiteralPath $target)) { throw "Launcher not found: $target" }
$link = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Elhagry ERP.lnk'
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
if ((Test-Path -LiteralPath $link) -and $shortcut.TargetPath -and $shortcut.TargetPath -ne $target) {
    throw "Another shortcut with this name already exists: $link -> $($shortcut.TargetPath)"
}
$shortcut.TargetPath = $target
$shortcut.WorkingDirectory = $root
if (Test-Path -LiteralPath $icon) { $shortcut.IconLocation = "$icon,0" }
$shortcut.Description = 'Elhagry ERP'
$shortcut.Save()
Write-Output "Created: $link"
