'use strict';

const { spawn } = require('node:child_process');
const path = require('node:path');
const { createInterface } = require('node:readline');

// Ask only whether the foreground client covers its whole monitor. No screen
// captures, titles or process lists. One hidden process, exits on stdin EOF.
const probe = String.raw`
$ErrorActionPreference='Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class Foreground {
  [StructLayout(LayoutKind.Sequential)] struct Rect { public int x,y,r,b; }
  [StructLayout(LayoutKind.Sequential)] struct Monitor { public int size; public Rect rect,work; public int flags; }
  [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] static extern IntPtr GetShellWindow();
  [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr h, out Rect rect);
  [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr h, ref Rect point);
  [DllImport("user32.dll")] static extern IntPtr MonitorFromWindow(IntPtr h, uint mode);
  [DllImport("user32.dll")] static extern bool GetMonitorInfo(IntPtr h, ref Monitor monitor);
  [DllImport("user32.dll")] static extern int GetClassName(IntPtr h, System.Text.StringBuilder text, int count);
  public static bool Covered() {
    IntPtr h = GetForegroundWindow();
    if (h == IntPtr.Zero || h == GetShellWindow()) return false;
    var name = new System.Text.StringBuilder(64);
    GetClassName(h, name, 64);
    if (name.ToString() == "WorkerW" || name.ToString() == "Progman") return false;
    Rect w;
    Monitor m = new Monitor(); m.size = Marshal.SizeOf(m);
    if (!GetMonitorInfo(MonitorFromWindow(h,2), ref m) || !GetClientRect(h,out w) || !ClientToScreen(h,ref w)) return false;
    return w.x <= m.rect.x && w.y <= m.rect.y && w.x+w.r >= m.rect.r && w.y+w.b >= m.rect.b;
  }
}
'@
while ($null -ne [Console]::ReadLine()) {
  [Console]::WriteLine([int][Foreground]::Covered())
}
`;

function watchFullscreen(report) {
  const exe = path.join(process.env.SystemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
  const proc = spawn(exe, ['-NoLogo','-NonInteractive','-NoProfile','-EncodedCommand',
    Buffer.from(probe, 'utf16le').toString('base64')], { windowsHide: true, stdio: ['pipe','pipe','ignore'] });
  let stopped = false, last;
  const timer = setInterval(() => { if (proc.stdin.writable) proc.stdin.write('\n'); }, 650);
  function stop() {
    if (stopped) return;
    stopped = true;
    clearInterval(timer);
    proc.stdin.end();
    proc.kill();
  }
  function failed() {
    if (!stopped) { stop(); report(false, true); }
  }
  proc.once('error', failed);
  proc.once('close', failed);
  proc.stdin.on('error', failed);
  createInterface({ input: proc.stdout }).on('line', line => {
    if (stopped || !/^[01]$/.test(line) || last === line) return;
    last = line;
    report(line === '1');
  });
  return stop;
}

module.exports = { watchFullscreen };
