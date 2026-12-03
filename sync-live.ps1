# sync-live.ps1 - Fast rollout of Python backend + chat UI changes into the live Atlas Chat install.
# Syncs atlas-rust-desktop/src-tauri/resources/atlas into the installed app\atlas folder in seconds,
# skipping Nuitka core compilation and NSIS packaging. Pass -BuildExe to also rebuild atlas-desktop.exe.
# Keep this file ASCII only (Windows PowerShell 5.1 reads BOM-less files as ANSI).
[CmdletBinding()]
param(
    [string]$InstallDir,
    [switch]$CloseApp,
    [switch]$SkipAppCheck,
    [switch]$BuildExe,
    [switch]$Launch,
    [switch]$DryRun,
    [switch]$SkipCheck,
    [switch]$AllowDirty
)
$ErrorActionPreference = "Stop"
$Timer = [System.Diagnostics.Stopwatch]::StartNew()

$Root = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
$Desktop = Join-Path $Root "atlas-rust-desktop"
$Tauri = Join-Path $Desktop "src-tauri"
$SourceAtlas = Join-Path $Tauri "resources\atlas"

if (!(Test-Path -LiteralPath $SourceAtlas -PathType Container)) {
    throw "Source resources folder missing: $SourceAtlas"
}

function Resolve-AtlasInstallDir {
    param([string]$Explicit)
    if (-not [string]::IsNullOrWhiteSpace($Explicit)) {
        return [System.IO.Path]::GetFullPath($Explicit)
    }
    $localApp = Join-Path $Root "app"
    # Prefer the real Start Menu install (Registry / %LOCALAPPDATA%\atlas-chat\app) over a stale repo app\ folder.
    try {
        $regPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Atlas Chat"
        if (Test-Path -LiteralPath $regPath) {
            $loc = (Get-ItemProperty -LiteralPath $regPath -Name "InstallLocation" -ErrorAction SilentlyContinue).InstallLocation
            if (-not [string]::IsNullOrWhiteSpace($loc)) {
                $clean = $loc.Trim().Trim('"')
                if (Test-Path -LiteralPath (Join-Path $clean "atlas") -PathType Container) {
                    if (Test-Path -LiteralPath (Join-Path $localApp "atlas") -PathType Container) {
                        Write-Host "NOTE: Ignoring stale repo folder $localApp; syncing real Start Menu install at $clean" -ForegroundColor Yellow
                    }
                    return $clean
                }
            }
        }
    } catch { }
    if ($env:LOCALAPPDATA) {
        $userApp = Join-Path $env:LOCALAPPDATA "atlas-chat\app"
        if (Test-Path -LiteralPath (Join-Path $userApp "atlas") -PathType Container) {
            if (Test-Path -LiteralPath (Join-Path $localApp "atlas") -PathType Container) {
                Write-Host "NOTE: Ignoring stale repo folder $localApp; syncing real Start Menu install at $userApp" -ForegroundColor Yellow
            }
            return $userApp
        }
    }
    if (Test-Path -LiteralPath (Join-Path $localApp "atlas") -PathType Container) {
        return $localApp
    }
    throw "Could not find an existing Atlas Chat install (checked registry, %LOCALAPPDATA%\atlas-chat\app, and $localApp). Run .\build-release.ps1 and the installer once first, or pass -InstallDir."
}

$TargetInstall = Resolve-AtlasInstallDir -Explicit $InstallDir
$DestAtlas = Join-Path $TargetInstall "atlas"
if (!(Test-Path -LiteralPath $DestAtlas -PathType Container)) {
    throw "Installed atlas folder missing: $DestAtlas. Run the installer once first."
}

if (-not $BuildExe) {
    $InstalledExe = Join-Path $TargetInstall "atlas-desktop.exe"
    if (Test-Path -LiteralPath $InstalledExe -PathType Leaf) {
        $ExeTime = (Get-Item -LiteralPath $InstalledExe).LastWriteTimeUtc
        $NativePaths = @(
            (Join-Path $Desktop "src"),
            (Join-Path $Tauri "src"),
            (Join-Path $Desktop "package.json"),
            (Join-Path $Desktop "vite.config.ts")
        )
        $NewerNative = @()
        foreach ($p in $NativePaths) {
            if (Test-Path -LiteralPath $p -PathType Container) {
                $NewerNative += Get-ChildItem -LiteralPath $p -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $_.LastWriteTimeUtc -gt $ExeTime }
            } elseif (Test-Path -LiteralPath $p -PathType Leaf) {
                $it = Get-Item -LiteralPath $p
                if ($it.LastWriteTimeUtc -gt $ExeTime) { $NewerNative += $it }
            }
        }
        if ($NewerNative.Count -gt 0) {
            Write-Host "`nWARNING: $($NewerNative.Count) React/Rust desktop shell file(s) are newer than your installed atlas-desktop.exe." -ForegroundColor Yellow
            Write-Host "         Plain -HotSync only updates Python + chat UI (index.html) and will NOT rebuild desktop tabs or Rust code." -ForegroundColor Yellow
            Write-Host "         To update the desktop shell too, run:" -ForegroundColor Yellow
            Write-Host "           .\build-release.ps1 -HotSync -BuildExe -CloseApp -Launch" -ForegroundColor Cyan
            Write-Host "         Or run a full Fast-NSIS installer build:  .\build-release.ps1 -CloseApp`n" -ForegroundColor Cyan
        }
    }
}

Write-Host "Source:  $SourceAtlas" -ForegroundColor Cyan
Write-Host "Install: $TargetInstall" -ForegroundColor Cyan
if ($DryRun) {
    Write-Host "MODE: DRY RUN (no files will be changed)" -ForegroundColor Yellow
}

# Dirty-tree guard: the sync mirrors the working tree, so uncommitted (unreviewed, unmerged) edits
# would go live and a later clean build would silently revert them. Sync committed code only,
# or pass -AllowDirty on purpose.
function Get-AtlasUncommittedFiles {
    param([string]$RepoRoot, [string]$RelPath)
    $git = Get-Command git -ErrorAction SilentlyContinue
    if (-not $git) { return $null }
    $out = & git -C $RepoRoot status --porcelain --untracked-files=all -- $RelPath 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return ,@($out | Where-Object { $_ -and $_.Trim() })  # leading comma: keep an empty array (not $null)
}
$Dirty = Get-AtlasUncommittedFiles -RepoRoot $Root -RelPath "atlas-rust-desktop/src-tauri/resources/atlas"
if ($null -eq $Dirty) {
    Write-Host "NOTE: git not available here; cannot check for uncommitted changes." -ForegroundColor Yellow
} elseif ($Dirty.Count -gt 0) {
    Write-Host "`nUNCOMMITTED CHANGES in the shipped folder ($($Dirty.Count) file(s)):" -ForegroundColor Yellow
    $Dirty | Select-Object -First 20 | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
    if ($AllowDirty) {
        Write-Host "-AllowDirty given: syncing them anyway." -ForegroundColor Yellow
    } elseif ($DryRun) {
        Write-Host "A real sync would stop here. Commit/merge them first, or pass -AllowDirty." -ForegroundColor Yellow
    } else {
        throw "Refusing to sync uncommitted changes into the live app (a later clean build would revert them). Merge them first, run this script from a clean checkout of the merged branch, or pass -AllowDirty."
    }
}

if (-not $SkipCheck) {
    Write-Host "`n===== CHECK BUNDLED BACKEND =====" -ForegroundColor Cyan
    $BundledPython = Join-Path $SourceAtlas "runtime\python\python.exe"
    $PyCmd = if (Test-Path -LiteralPath $BundledPython -PathType Leaf) { $BundledPython } else { "python" }
    & $PyCmd (Join-Path $Root "check-bundle.py")
    if ($LASTEXITCODE -ne 0) {
        throw "Bundle check failed. Live install was not modified."
    }
}

# The llama-swap / llama-server processes this script may stop. The Atlas web app (a separate program) starts
# its own llama-server on port 8083 with "--alias atlas-web" on its command line. That one is left alone. So is a llama-server whose command
# line Windows does not give: it may be that one.
# The same test is in build-release.ps1 and in mcp_chat.py (_OTHER_APP_PATTERN).
function Get-AtlasModelProcesses {
    @(Get-CimInstance Win32_Process -Filter "Name='llama-swap.exe' OR Name='llama-server.exe'" -ErrorAction Stop |
        Where-Object { $_.Name -eq 'llama-swap.exe' -or ($_.CommandLine -and $_.CommandLine -cnotmatch '^(?:[^\x22]|\x22[^\x22]*\x22)*?\s--alias\s+(?:atlas-web|\x22atlas-web\x22)(?!\S)') })
}

function Assert-AtlasClosedForSync {
    if ($SkipAppCheck -or $DryRun) {
        return
    }
    $appNames = @("atlas-desktop")
    $apps = @(Get-Process -Name $appNames -ErrorAction SilentlyContinue)
    $models = @(Get-AtlasModelProcesses)
    if (($apps.Count -eq 0) -and ($models.Count -eq 0)) {
        return
    }
    Write-Host "`n===== CHECK RUNNING ATLAS =====" -ForegroundColor Cyan
    foreach ($proc in $apps) {
        Write-Host ("  running: {0} (PID {1})" -f $proc.ProcessName, $proc.Id) -ForegroundColor Yellow
    }
    foreach ($proc in $models) {
        Write-Host ("  running: {0} (PID {1})" -f $proc.Name, $proc.ProcessId) -ForegroundColor Yellow
    }
    if (-not $CloseApp) {
        $answer = Read-Host "Close Atlas so updated files take effect cleanly? [Y/n]"
        if ($answer -match '^(n|no)$') {
            throw "Sync cancelled. Close Atlas Chat first, or run .\sync-live.ps1 -CloseApp."
        }
    }
    # Ask server.py to shut down gracefully first so MCP servers & watchdog exit cleanly
    try {
        Invoke-RestMethod -Uri "http://127.0.0.1:8090/api/shutdown" -Method Post -Headers @{ Origin = "http://127.0.0.1:8090" } -Body "{}" -ContentType "application/json" -TimeoutSec 2 -ErrorAction SilentlyContinue | Out-Null
        Start-Sleep -Milliseconds 400
    } catch { }
    foreach ($proc in $apps) {
        try { [void]$proc.CloseMainWindow() } catch { }
    }
    $deadline = (Get-Date).AddSeconds(20)
    while (((Get-Date) -lt $deadline) -and (@(Get-Process -Name $appNames -ErrorAction SilentlyContinue).Count -gt 0)) {
        Start-Sleep -Milliseconds 400
    }
    $still = @(Get-Process -Name $appNames -ErrorAction SilentlyContinue)
    if ($still.Count -gt 0) {
        $still | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 1
    }
    $left = @(Get-AtlasModelProcesses)
    if ($left.Count -gt 0) {
        # By process id, never by name: by name also stops the model server of the Atlas web app.
        foreach ($proc in $left) { Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 1
    }
    if (@(Get-Process -Name $appNames -ErrorAction SilentlyContinue).Count -gt 0) {
        throw "Atlas is still running and could not be closed."
    }
}

Assert-AtlasClosedForSync

if ($BuildExe) {
    Write-Host "`n===== REBUILD DESKTOP EXE (Vite + Cargo incremental) =====" -ForegroundColor Cyan
    $LockFile = Join-Path $Desktop "package-lock.json"
    $LockStamp = Join-Path $Desktop "node_modules\.atlas-lock.sha256"
    $NeedNpmCi = !(Test-Path -LiteralPath (Join-Path $Desktop "node_modules\.bin\vite.cmd") -PathType Leaf)
    if (-not $NeedNpmCi -and (Test-Path -LiteralPath $LockFile -PathType Leaf)) {
        $CurHash = (Get-FileHash -LiteralPath $LockFile -Algorithm SHA256).Hash
        $PrevHash = if (Test-Path -LiteralPath $LockStamp -PathType Leaf) { (Get-Content -LiteralPath $LockStamp -Raw).Trim() } else { "" }
        if ($CurHash -ne $PrevHash) { $NeedNpmCi = $true }
    }
    if ($NeedNpmCi) {
        Write-Host "node_modules missing or package-lock.json changed: running npm ci in $Desktop" -ForegroundColor Cyan
        Push-Location $Desktop
        try {
            & npm.cmd ci
            if ($LASTEXITCODE -ne 0) { throw "npm ci failed." }
            if (Test-Path -LiteralPath $LockFile -PathType Leaf) {
                (Get-FileHash -LiteralPath $LockFile -Algorithm SHA256).Hash | Set-Content -LiteralPath $LockStamp -NoNewline
            }
        }
        finally { Pop-Location }
    }
    $LocalBuild = Join-Path $Root "local-build.json"
    $env:ATLAS_BUILD_DATA_ROOT = ""
    if (Test-Path -LiteralPath $LocalBuild) {
        $DataRoot = [string]((Get-Content -LiteralPath $LocalBuild -Raw | ConvertFrom-Json).data_root)
        if (-not [string]::IsNullOrWhiteSpace($DataRoot)) {
            $env:ATLAS_BUILD_DATA_ROOT = $DataRoot.Trim()
        }
    }
    try {
        Push-Location $Desktop
        $ErrorActionPreference = "Continue"
        & npm.cmd run build
        $FrontExit = $LASTEXITCODE
        $ErrorActionPreference = "Stop"
        if ($FrontExit -ne 0) { throw "Frontend build failed with exit code $FrontExit." }

        Push-Location $Tauri
        $ErrorActionPreference = "Continue"
        & cargo build --release
        $CargoExit = $LASTEXITCODE
        $ErrorActionPreference = "Stop"
        if ($CargoExit -ne 0) { throw "Cargo release build failed with exit code $CargoExit." }
    } finally {
        Remove-Item Env:ATLAS_BUILD_DATA_ROOT -ErrorAction SilentlyContinue
        while ((Get-Location).Path -ne $Root -and (Get-Location).Path -match "atlas-rust-desktop") {
            Pop-Location
        }
    }
}

Write-Host "`n===== SYNC RESOURCES TO LIVE INSTALL =====" -ForegroundColor Cyan

$PersonalTop = @(
    "runtime", "data.json", "data", ".atlas", "logs", "bots",
    "exports", "swarm-workspaces", "swarm-output", "settings.local.json"
)
$SkipDirNames = @("__pycache__", ".pytest_cache", ".git")
$SourceBase = (Get-Item -LiteralPath $SourceAtlas).FullName.TrimEnd('\')
$DestBase = (Get-Item -LiteralPath $DestAtlas).FullName.TrimEnd('\')

function Test-SkippedRelPath {
    param([string]$RelPath)
    $parts = $RelPath -split '[\\/]'
    if ($parts.Length -ge 1 -and ($PersonalTop -contains $parts[0])) {
        return $true
    }
    foreach ($p in $parts) {
        if ($SkipDirNames -contains $p) { return $true }
    }
    if ($RelPath -match '\.(pyc|pyo|log|pyd)$') {
        return $true
    }
    return $false
}

$SourceFiles = @{}
foreach ($file in (Get-ChildItem -LiteralPath $SourceBase -File -Recurse)) {
    $rel = $file.FullName.Substring($SourceBase.Length).TrimStart('\')
    if (Test-SkippedRelPath -RelPath $rel) { continue }
    $SourceFiles[$rel] = $file
}

$Updated = 0
$Unchanged = 0
$Removed = 0
$RemovedPyd = 0

foreach ($rel in ($SourceFiles.Keys | Sort-Object)) {
    $src = $SourceFiles[$rel]
    $dst = Join-Path $DestBase $rel
    $needsCopy = $true
    if (Test-Path -LiteralPath $dst -PathType Leaf) {
        $dstItem = Get-Item -LiteralPath $dst
        if ($dstItem.Length -eq $src.Length) {
            $srcHash = (Get-FileHash -LiteralPath $src.FullName -Algorithm SHA256).Hash
            $dstHash = (Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash
            if ($srcHash -eq $dstHash) {
                $needsCopy = $false
            }
        }
    }
    if ($needsCopy) {
        Write-Host "  sync: $rel" -ForegroundColor Green
        if (-not $DryRun) {
            $parent = Split-Path -Parent $dst
            if (!(Test-Path -LiteralPath $parent -PathType Container)) {
                New-Item -ItemType Directory -Path $parent -Force | Out-Null
            }
            Copy-Item -LiteralPath $src.FullName -Destination $dst -Force
        }
        $Updated++
    } else {
        $Unchanged++
    }
}

# Remove compiled .pyd files outside runtime\ so Python runs the synced .py sources,
# and remove stale non-runtime files that were deleted from resources/atlas.
foreach ($file in (Get-ChildItem -LiteralPath $DestBase -File -Recurse)) {
    $rel = $file.FullName.Substring($DestBase.Length).TrimStart('\')
    $parts = $rel -split '[\\/]'
    if ($parts.Length -ge 1 -and ($PersonalTop -contains $parts[0])) { continue }
    if ($file.Extension -eq ".pyd") {
        Write-Host "  clear compiled module: $rel" -ForegroundColor Yellow
        if (-not $DryRun) { Remove-Item -LiteralPath $file.FullName -Force }
        $RemovedPyd++
        continue
    }
    if (Test-SkippedRelPath -RelPath $rel) { continue }
    if ($rel -eq "settings.json") { continue }
    if ($rel -eq "BUILD_INFO.json") { continue }   # build stamp written below, not a stale source file
    if (-not $SourceFiles.ContainsKey($rel)) {
        Write-Host "  remove stale: $rel" -ForegroundColor Yellow
        if (-not $DryRun) { Remove-Item -LiteralPath $file.FullName -Force }
        $Removed++
    }
}

if ($BuildExe) {
    $BuiltExe = Join-Path $Tauri "target\release\atlas-desktop.exe"
    $DestExe = Join-Path $TargetInstall "atlas-desktop.exe"
    if (!(Test-Path -LiteralPath $BuiltExe -PathType Leaf)) {
        throw "Built executable missing: $BuiltExe"
    }
    Write-Host "  sync: atlas-desktop.exe" -ForegroundColor Green
    if (-not $DryRun) {
        Copy-Item -LiteralPath $BuiltExe -Destination $DestExe -Force
    }
}

Write-Host ("`nSync complete in {0:F2}s: {1} updated, {2} unchanged, {3} stale removed, {4} .pyd cleared." -f $Timer.Elapsed.TotalSeconds, $Updated, $Unchanged, $Removed, $RemovedPyd) -ForegroundColor Cyan

# FAILSAFE: stamp the install with the exact commit it was built from, so a stale install can be
# noticed (get_update.py reads this and warns when the running install is behind your branch).
if (-not $DryRun) {
    try {
        # git may be unavailable; keep the whole stamp (including these calls) non-fatal so -Launch still runs.
        $sha    = (& git -C $PSScriptRoot rev-parse HEAD 2>$null | Select-Object -First 1)
        $branch = (& git -C $PSScriptRoot rev-parse --abbrev-ref HEAD 2>$null | Select-Object -First 1)
        $dirty  = [bool]((& git -C $PSScriptRoot status --porcelain --untracked-files=no 2>$null) | Select-Object -First 1)
        # The exe's provenance only advances when the exe was actually rebuilt (-BuildExe). On a
        # resources-only sync keep the previous exe commit, so get_update still flags a stale native build.
        # With no earlier stamp the exe's commit is not known. Say so; never claim it matches HEAD.
        $exeCommit = $(if ($BuildExe) { "$sha".Trim() } else { "unknown" })
        if (-not $BuildExe) {
            $prevInfo = Join-Path $DestBase "BUILD_INFO.json"
            if (Test-Path -LiteralPath $prevInfo) {
                try {
                    $prev = Get-Content -LiteralPath $prevInfo -Raw | ConvertFrom-Json
                    if ($prev.commit) { $exeCommit = "$($prev.commit)".Trim() }
                } catch { }
            }
        }
        $info = [ordered]@{
            commit           = $exeCommit            # provenance of the running exe (what a rebuild fixes)
            resources_commit = "$sha".Trim()         # provenance of the synced Python / chat-UI resources
            branch   = "$branch".Trim()
            built_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
            built_by = $(if ($BuildExe) { "sync-live" } else { "sync-live (resources only)" })
            dirty    = $dirty
        }
        $info | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $DestBase "BUILD_INFO.json") -Encoding utf8
        $short = if ($info.commit.Length -ge 8) { $info.commit.Substring(0, 8) } else { $info.commit }
        Write-Host ("Stamped BUILD_INFO.json: exe {0} on {1}{2}" -f $short, $info.branch, $(if ($dirty) { ' (dirty tree)' } else { '' })) -ForegroundColor DarkGray
    } catch {
        Write-Host "NOTE: could not write BUILD_INFO.json ($($_.Exception.Message)); provenance unavailable." -ForegroundColor Yellow
    }
}

if ($Launch -and -not $DryRun) {
    $ExeToRun = Join-Path $TargetInstall "atlas-desktop.exe"
    if (Test-Path -LiteralPath $ExeToRun -PathType Leaf) {
        Write-Host "Launching $ExeToRun ..." -ForegroundColor Green
        Start-Process -FilePath $ExeToRun
        $ExpectedHash = (Get-FileHash -LiteralPath (Join-Path $DestBase "index.html") -Algorithm SHA256).Hash.ToLower().Substring(0, 16)
        $Deadline = (Get-Date).AddSeconds(20)
        $Verified = $false
        while ((Get-Date) -lt $Deadline) {
            try {
                $h = Invoke-RestMethod -Uri "http://127.0.0.1:8090/api/health" -TimeoutSec 2 -ErrorAction Stop
                if ($h.ok -and $h.index_sha256 -eq $ExpectedHash) {
                    Write-Host ("Verified live server boot_id={0} index_sha256={1} (matches synced UI)" -f $h.boot_id, $h.index_sha256) -ForegroundColor Green
                    $Verified = $true
                    break
                }
            } catch { }
            Start-Sleep -Milliseconds 500
        }
        if (-not $Verified) {
            Write-Host "NOTE: Atlas launched; /api/health did not confirm synced index hash within 20s (it may still be booting llama-swap)." -ForegroundColor Yellow
        }
    }
}
