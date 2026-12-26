; electron-builder calls this hook before install and uninstall.
!macro customCheckAppRunning
  Push $0
  Push $1
  StrCpy $1 "$SYSDIR\WindowsPowerShell\v1.0\powershell.exe"
  IfFileExists "$WINDIR\Sysnative\WindowsPowerShell\v1.0\powershell.exe" 0 +2
    StrCpy $1 "$WINDIR\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
  ; Compare executable paths, then stop only the process objects we inspected.
  ; Pass the path as data so punctuation in the install directory stays literal.
  System::Call 'Kernel32::SetEnvironmentVariable(t "SHIKI_INSTALL_DIR", t "$INSTDIR")'
  nsExec::ExecToLog `"$1" -NoProfile -NonInteractive -Command "if ($$env:SHIKI_INSTALL_DIR) { $$targets = @((Join-Path $$env:SHIKI_INSTALL_DIR 'Shikigami Protocol.exe'), (Join-Path $$env:SHIKI_INSTALL_DIR 'resources\server.exe')); Get-Process -Name 'Shikigami Protocol','server' -ErrorAction SilentlyContinue | Where-Object { $$targets -contains $$_.Path } | Stop-Process -Force }"`
  Pop $0
  Pop $1
  Pop $0
!macroend

!macro customUnInstall
  ; Now remove the installation directory (including runtime-generated files)
  RMDir /r "$INSTDIR"
!macroend
