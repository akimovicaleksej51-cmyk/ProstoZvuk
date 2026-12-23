# Просто Свет: мост + Titan + программа одним щелчком.
# ===== НАСТРОЙКИ (менять только если что-то не так) =====
$BridgeArgs = 'sacn 10'       # как в старом запуске: sACN, вселенная 10 — свет идёт в Titan на этом ноутбуке
$AppUrl     = 'https://akimovicaleksej51-cmyk.github.io/ProstoZvuk/svet/'
$TitanPath  = ''              # пусто = найти Titan автоматически
# =========================================================
$ErrorActionPreference = 'SilentlyContinue'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here
# мост, запущенный раньше, чем обновились его файлы, перезапускаем (но не во время режима «Идёт шоу»)
function Test-ShowOn {
  try {
    $st = Get-Content (Join-Path $here 'pult_state.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $st.show) { return $false }
    $now = ([DateTime]::UtcNow - [DateTime]'1970-01-01').TotalSeconds
    return (($now - [double]$st.show) -lt 50400)
  } catch { return $false }
}
function Test-Old($proc, $files) {
  if (Test-ShowOn) { return $false }
  foreach ($q in $proc) { foreach ($f in $files) {
    $i = Get-Item $f -ErrorAction SilentlyContinue
    if ($i -and $q.CreationDate -and $i.LastWriteTime -gt $q.CreationDate) { return $true }
  } }
  return $false
}
function Say($t, $c = 'Gray') { Write-Host $t -ForegroundColor $c }
Say '=== Просто Свет ===' 'Cyan'

# 1) ярлык «Просто Свет» на рабочем столе (обновляется при каждом запуске)
try {
  $desk = [Environment]::GetFolderPath('Desktop')
  $ws = New-Object -ComObject WScript.Shell
  $lnk = $ws.CreateShortcut((Join-Path $desk 'Просто Свет.lnk'))
  $lnk.TargetPath = Join-Path $here 'Запустить Просто Свет.bat'
  $lnk.WorkingDirectory = $here
  $lnk.WindowStyle = 7
  $lnk.Description = 'Просто Свет: мост, Titan и программа'
  $chr = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe", "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe", "$env:LocalAppData\Google\Chrome\Application\chrome.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
  if ($chr) { $lnk.IconLocation = "$chr,0" }
  $lnk.Save()
} catch {}

# 2) мост (окно свёрнуто на панели задач — НЕ закрывать во время работы)
$py = $null
foreach ($c in 'py', 'python') { if (Get-Command $c -ErrorAction SilentlyContinue) { $py = $c; break } }
if (-not $py) { Say 'Не найден Python! Установите с python.org (галочка "Add python.exe to PATH").' 'Red' }
else {
  # старый автозапуск моста из прошлой папки больше не нужен — убираем, и останавливаем старые мосты из других папок
  Remove-Item (Join-Path ([Environment]::GetFolderPath('Startup')) 'ProstoSvet-most.lnk') -Force -ErrorAction SilentlyContinue
  Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*artnet_bridge*' -and $_.CommandLine -notlike "*$here*" } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Say 'Остановлен старый мост из прошлой папки.' 'Yellow' }
  Start-Sleep -Milliseconds 300
  $running = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*artnet_bridge*' -and $_.CommandLine -like "*$here*" }
  if ($running -and (Test-Old $running @("$here\artnet_bridge.py", "$here\pult_hub.py"))) {
    $running | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Start-Sleep -Milliseconds 700
    $running = $null
    Say 'Вышло обновление моста — перезапускаю его.' 'Yellow'
  }
  if ($running) { Say 'Мост уже запущен.' 'Green' }
  else {
    & $py -c "import websockets" 2>$null
    if ($LASTEXITCODE -ne 0) { Say 'Ставлю модуль websockets…' 'Yellow'; & $py -m pip install --user websockets | Out-Null }
    $a = "-u `"$here\artnet_bridge.py`" $BridgeArgs".Trim()
    Start-Process -FilePath $py -ArgumentList $a -WorkingDirectory $here -WindowStyle Minimized
    Say "Мост запущен ($BridgeArgs). Его окно — на панели задач." 'Green'
  }
}

# 2б) пульт микшера (X32 / X Air) — папка mixer рядом (ноутбук скачивает её с сайта сам)
$mx = Join-Path $here 'mixer\xair_bridge.py'
if ($py -and (Test-Path $mx)) {
  $mrun = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*xair_bridge*' }
  if ($mrun -and (Test-Old $mrun @($mx))) {
    $mrun | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Start-Sleep -Milliseconds 700
    $mrun = $null
    Say 'Вышло обновление пульта микшера — перезапускаю его.' 'Yellow'
  }
  if (-not $mrun) { Start-Process -FilePath $py -ArgumentList "-u `"$mx`"" -WorkingDirectory (Join-Path $here 'mixer') -WindowStyle Minimized; Say 'Пульт микшера запущен (окно на панели задач).' 'Green' }
} elseif ($py) { Say 'Пульт микшера скачается с сайта и запустится со следующего раза.' 'Yellow' }

# 3) Titan
$titanUp = Get-Process | Where-Object { $_.ProcessName -match 'titan' }
if ($titanUp) { Say 'Titan уже открыт.' 'Green' }
else {
  $t = $TitanPath
  if (-not $t) {
    $menus = @([Environment]::GetFolderPath('CommonStartMenu'), [Environment]::GetFolderPath('StartMenu'), [Environment]::GetFolderPath('CommonDesktopDirectory'), [Environment]::GetFolderPath('Desktop'))
    $all = $menus | ForEach-Object { Get-ChildItem -Path $_ -Recurse -Filter '*.lnk' -ErrorAction SilentlyContinue }
    $t = $all | Where-Object { $_.BaseName -match 'Titan ?Go' } | Select-Object -First 1 -ExpandProperty FullName
    if (-not $t) { $t = $all | Where-Object { $_.BaseName -match 'Titan' -and $_.BaseName -notmatch 'Simulator|Uninstall|Help|Manual|удал|справ|симул' } | Select-Object -First 1 -ExpandProperty FullName }
  }
  if (-not $t) {
    $roots = @("$env:ProgramFiles\Avolites", "${env:ProgramFiles(x86)}\Avolites") | Where-Object { Test-Path $_ }
    $t = Get-ChildItem $roots -Recurse -Filter 'Titan*.exe' | Where-Object { $_.Name -notmatch 'uninst|setup|update|crash|service' } | Sort-Object { $_.Name.Length } | Select-Object -First 1 -ExpandProperty FullName
  }
  if ($t) { Start-Process -FilePath $t; Say "Titan запускается: $t" 'Green' }
  else { Say 'Titan не нашёлся автоматически — откройте его сами (или впишите путь в $TitanPath в файле start.ps1).' 'Yellow' }
}

# 4) программа
Start-Sleep -Seconds 2
$chrome = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe", "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe", "$env:LocalAppData\Google\Chrome\Application\chrome.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if ($chrome) { Start-Process -FilePath $chrome -ArgumentList "--app=$AppUrl" } else { Start-Process "msedge" -ArgumentList "--app=$AppUrl" }
Say 'Программа открывается.' 'Green'
Say ''
Say 'Пульт для iPad: подключите iPad к хот-споту ноутбука и откройте в Safari  http://192.168.137.1:8770  (там же раздел «Микшер»)' 'Cyan'
Start-Sleep -Seconds 6
