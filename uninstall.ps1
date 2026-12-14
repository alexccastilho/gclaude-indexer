<#
.SYNOPSIS
    Removes GClaude Indexer from this machine, item by item, with
    confirmation.

.DESCRIPTION
    It is organised around one distinction, and everything else follows
    from it.

    WHAT THIS INSTALLATION OWNS is removed on request without ceremony:
    the virtual environment, the desktop shortcuts, the local catalog and
    settings, the sensor DLLs, the unpacked Ghostscript, the PATH entries
    and environment variables the installer added. Nothing else on the
    machine put them there and nothing else uses them.

    WHAT THIS INSTALLATION MERELY INSTALLED is a different matter.
    Tesseract, Ghostscript, Ollama and Python are ordinary programs that
    other software on this machine may depend on — the installer chose
    them, it does not own them. Each is offered separately, with what is
    known about who else might be using it, and removed only if you say so.
    `-RemoveAll` says yes to all of them in one go; `-KeepDependencies`
    says no to all of them.

    WHAT IT NEVER TOUCHES, under any flag, is your work: the projects'
    output folders, the databases inside them, the OCR'd PDFs, the
    generated indexes. Those are documents, not installation artefacts.
    The script lists where they are so you can decide about them yourself,
    in your own time, with Explorer.

    Also never touched: the Ollama models you downloaded yourself. Only
    the classification models this program's installer downloaded can be
    removed, by name, as a separate question; the model store as a whole
    is never deleted.

.PARAMETER RemoveAll
    Answers yes to every question, including the shared dependencies.
    Still never deletes project folders.

.PARAMETER KeepDependencies
    Answers no to every shared dependency (Tesseract, Ghostscript, Ollama,
    Python, the model store) and yes to everything this installation owns.
    The usual choice for a machine that uses those programs for other work.

.PARAMETER WhatIfOnly
    Lists exactly what would be removed and removes nothing. Run this
    first if you want to see the plan.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File uninstall.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File uninstall.ps1 -KeepDependencies

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File uninstall.ps1 -WhatIfOnly
#>

param(
    [switch]$RemoveAll,
    [switch]$KeepDependencies,
    [switch]$WhatIfOnly,
    # Your project list and your shared-catalog setting. Kept by
    # every other mode, including -RemoveAll, and removed only when this
    # is passed. Uninstalling the program is not the same act as throwing
    # away the record of what you indexed with it, and the second one has
    # to be asked for by name.
    [switch]$RemoveUserData,
    # Granular removal: name exactly which shared components go.
    # Valid names: tesseract, ghostscript, ollama, models, python.
    #
    # All-or-nothing was the only choice before, and it is the wrong shape
    # for this question — someone who wants Ollama gone may well be using
    # Ghostscript for something else. When this list is given it decides
    # the shared components on its own; anything not named stays.
    [string[]]$Components = @(),
    # Test door: define the functions and return without uninstalling
    # anything, so `Confirm-Step` can be exercised on its own.
    [switch]$DryRunContract
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$LocalFolder = Join-Path $env:LOCALAPPDATA "GClaudeIndexer"
$DesktopFolder = [Environment]::GetFolderPath("Desktop")

# Everything removed, for the summary at the end. A list, not a running
# count: a person deciding whether the machine is clean wants to see the
# names.
$Removed = New-Object System.Collections.Generic.List[string]
$Kept = New-Object System.Collections.Generic.List[string]

function Invoke-NativeCommand {
    <#
    .SYNOPSIS
        Runs a scriptblock calling an external .exe without letting a line
        of its stderr end the script.

    .DESCRIPTION
        Same reason as in install.ps1: under `$ErrorActionPreference =
        "Stop"`, any stderr output from a native program becomes a
        terminating NativeCommandError. An uninstaller is exactly where
        that must not happen — `winget uninstall` for a package that is not
        installed writes to stderr, and the script would die halfway
        through, having removed some things and not others.
    #>
    param([Parameter(Mandatory)][scriptblock]$Body)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { & $Body } finally { $ErrorActionPreference = $previous }
}

function Confirm-Step {
    <#
    .SYNOPSIS
        Asks about one item. Returns $true to remove it.

    .DESCRIPTION
        The default is No for everything: an uninstaller that removes
        something because the user pressed Enter too quickly is worse than
        one that leaves a folder behind.
    #>
    param(
        [Parameter(Mandatory)][string]$Title,
        [string]$Detail = "",
        [switch]$IsSharedDependency,
        # The user's own work, as opposed to this installation's leavings.
        # There are three kinds of thing here, not two, and treating the
        # third as the second is what cost a real user their project list.
        [switch]$IsUserData,
        # Name under which `-Components` may ask for this one specifically.
        [string]$Component = ""
    )

    Write-Host ""
    Write-Host $Title -ForegroundColor Cyan
    if ($Detail) { Write-Host "  $Detail" }

    if ($WhatIfOnly) { return $false }

    # Granular mode. A named component obeys the list and nothing else —
    # not -RemoveAll, not -KeepDependencies — because the caller has said
    # precisely what it wants and guessing past that would be a worse
    # answer than the one it gave.
    if ($Component -and $Components.Count -gt 0) {
        if ($Components -contains $Component) {
            Write-Host "  yes (-Components)" -ForegroundColor Yellow
            return $true
        }
        Write-Host "  no (not in -Components)" -ForegroundColor Green
        return $false
    }

    # User data first, ahead of -RemoveAll. `-RemoveAll` is what the
    # Windows uninstaller's "also remove the dependencies" checkbox sends,
    # and that checkbox names Tesseract, Ghostscript, Ollama and Python —
    # it says nothing about the project list. A switch that answers yes to
    # everything must still not answer yes to something the person was
    # never asked about.
    if ($IsUserData) {
        if ($RemoveUserData) {
            Write-Host "  yes (-RemoveUserData)" -ForegroundColor Yellow
            return $true
        }
        if ($RemoveAll -or $KeepDependencies) {
            Write-Host "  no (your own data; pass -RemoveUserData to remove it)" -ForegroundColor Green
            return $false
        }
        $answer = Read-Host "  Remove YOUR OWN data? (y/N)"
        return $answer -match '^[SsYy]'
    }

    if ($RemoveAll) { Write-Host "  yes (-RemoveAll)" -ForegroundColor Yellow; return $true }
    if ($IsSharedDependency -and $KeepDependencies) {
        Write-Host "  no (-KeepDependencies)" -ForegroundColor Yellow
        return $false
    }
    if ($KeepDependencies -and -not $IsSharedDependency) {
        Write-Host "  yes (-KeepDependencies removes what belongs to this installation)" -ForegroundColor Yellow
        return $true
    }

    $answer = Read-Host "  Remove it? (y/N)"
    return $answer -match '^[SsYy]'
}

function Test-SamePathEntry {
    <#
    .SYNOPSIS
        Whether a PATH entry is this folder. Windows accepts an entry in
        double quotes, with spaces around or a trailing backslash.
    #>
    param([string]$Entry, [Parameter(Mandatory)][string]$Folder)
    return $Entry.Trim().Trim('"').TrimEnd('\') -eq $Folder.TrimEnd('\')
}

function Remove-PathEntry {
    <#
    .SYNOPSIS
        Takes a folder out of this user's PATH, in the registry.

    .DESCRIPTION
        Read and written with `DoNotExpandEnvironmentNames` and the
        original value kind, for the same reason `Add-UserPathEntry` does
        in install.ps1: the .NET convenience API expands `%USERPROFILE%`
        entries and writes the expanded text back, silently freezing a
        PATH the user deliberately wrote with variables in it. Removing an
        entry must not rewrite the other twenty.
    #>
    param([Parameter(Mandatory)][string]$Folder)
    try {
        $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $true)
        if (-not $key) { return $false }
        try {
            $stored = [string]$key.GetValue(
                "Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
            if (-not $stored) { return $false }
            $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
            try { $kind = $key.GetValueKind("Path") } catch { }
            $entries = @($stored -split ';' | Where-Object { $_ })
            $kept = @($entries | Where-Object { -not (Test-SamePathEntry -Entry $_ -Folder $Folder) })
            if ($kept.Count -eq $entries.Count) { return $false }
            $key.SetValue("Path", ($kept -join ';'), $kind)
            return $true
        } finally { $key.Close() }
    } catch {
        Write-Host "  could not edit PATH ($($_.Exception.Message)); remove $Folder by hand." -ForegroundColor Yellow
        return $false
    }
}

function Publish-EnvironmentChange {
    <#
    .SYNOPSIS
        Tells running programs that the environment changed.
    #>
    try {
        if (-not ("GClaudeIndexer.EnvironmentBroadcast" -as [type])) {
            Add-Type -Namespace "GClaudeIndexer" -Name "EnvironmentBroadcast" -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll", SetLastError = true, CharSet = System.Runtime.InteropServices.CharSet.Auto)]
public static extern System.IntPtr SendMessageTimeout(System.IntPtr hWnd, uint Msg, System.IntPtr wParam, string lParam, uint fuFlags, uint uTimeout, out System.UIntPtr lpdwResult);
'@
        }
        $result = [System.UIntPtr]::Zero
        [GClaudeIndexer.EnvironmentBroadcast]::SendMessageTimeout(
            [System.IntPtr]0xffff, 0x1A, [System.IntPtr]::Zero, "Environment", 2, 5000, [ref]$result) | Out-Null
    } catch {
        # Cosmetic: the values are already out of the registry either way.
    }
}

function Remove-ItemSafely {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][string]$Label)
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    try {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
        $Removed.Add($Label)
        Write-Host "  removed: $Path" -ForegroundColor Green
        return $true
    } catch {
        Write-Host "  could not remove $Path ($($_.Exception.Message))." -ForegroundColor Yellow
        Write-Host "  Close the system (and any window using the folder) and run this again." -ForegroundColor Yellow
        return $false
    }
}

function Get-RecordedModels {
    <#
    .SYNOPSIS
        The models the installer noted as downloaded by it.
    .DESCRIPTION
        Read from a file anyone using this account can edit, so each line
        has to look like a model name (`name:tag`, no leading dash) before
        it is ever handed to `ollama`. Anything else is dropped.
    #>
    param([Parameter(Mandatory)][string]$RecordPath)
    if (-not (Test-Path -LiteralPath $RecordPath)) { return @() }
    try {
        $lines = @(Get-Content -LiteralPath $RecordPath -ErrorAction Stop)
    } catch { return @() }
    $names = @($lines | ForEach-Object { "$_".Trim() } |
        Where-Object { $_ -match '^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}(:[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$' } |
        Select-Object -Unique)
    return $names
}

function Get-RecordedOllamaSettings {
    <#
    .SYNOPSIS
        The value the installer noted for each Ollama variable it set. Empty
        for an installation from before the note existed.
    #>
    param([Parameter(Mandatory)][string]$RecordPath)
    $recorded = @{}
    if (-not (Test-Path -LiteralPath $RecordPath)) { return $recorded }
    try {
        foreach ($line in @(Get-Content -LiteralPath $RecordPath -ErrorAction Stop)) {
            if ("$line".Trim() -match '^([A-Z][A-Z0-9_]*)=(.*)$') { $recorded[$Matches[1]] = $Matches[2] }
        }
    } catch { return @{} }
    return $recorded
}

function Test-InstallerValue {
    <#
    .SYNOPSIS
        Whether a variable still holds what the installer wrote.
    .DESCRIPTION
        With a note, only the noted value counts: the installer writes "1" or
        "0" depending on the card, and a person who went from one to the
        other chose it. With no note at all, any value some version of the
        installer could have written.
    #>
    param([Parameter(Mandatory)][string]$Name, [string]$Value, [string[]]$Defaults, [hashtable]$Recorded)
    if (-not $Value) { return $false }
    if ($Recorded.Count -gt 0) { return ($Recorded.ContainsKey($Name) -and $Recorded[$Name] -eq $Value) }
    return ($Defaults -contains $Value)
}

function Remove-RecordedModels {
    <#
    .SYNOPSIS
        Removes the given models with `ollama rm`, one by one.
    .DESCRIPTION
        By name and through Ollama itself, never by deleting its store:
        any other model on the machine stays exactly as it was. Returns
        the names that could not be removed.
    #>
    param([Parameter(Mandatory)][string]$OllamaPath, [string[]]$Models)
    $failed = @()
    # `ollama rm` talks to the Ollama server. With the server down it removes
    # nothing, so one is started for the removal and closed again after it.
    $ownServer = $null
    Invoke-NativeCommand { & $OllamaPath list 2>$null } | Out-Null
    if ($LASTEXITCODE -ne 0) {
        try {
            $ownServer = Start-Process -FilePath $OllamaPath -ArgumentList "serve" -WindowStyle Hidden -PassThru -ErrorAction Stop
        } catch { $ownServer = $null }
        foreach ($attempt in 1..15) {
            Start-Sleep -Seconds 1
            Invoke-NativeCommand { & $OllamaPath list 2>$null } | Out-Null
            if ($LASTEXITCODE -eq 0) { break }
        }
    }
    foreach ($model in $Models) {
        Invoke-NativeCommand { & $OllamaPath rm $model } | Out-Null
        if ($LASTEXITCODE -eq 0) {
            $Removed.Add("model $model")
            Write-Host "  removed model: $model" -ForegroundColor Green
        } else {
            $failed += $model
            Write-Host "  could not remove $model. To remove it later: ollama rm $model" -ForegroundColor Yellow
        }
    }
    if ($ownServer -and -not $ownServer.HasExited) {
        Stop-Process -Id $ownServer.Id -Force -ErrorAction SilentlyContinue
    }
    return $failed
}

function Get-SensorRuntimeRemovalScript {
    <#
    .SYNOPSIS
        What the administrator step runs to remove the sensor reader: that
        one folder, then its parent only when nothing else is left in it.
    #>
    param([Parameter(Mandatory)][string]$Folder, [Parameter(Mandatory)][string]$Parent)
    $folderText = $Folder.Replace("'", "''")
    $parentText = $Parent.Replace("'", "''")
    return @(
        "Remove-Item -LiteralPath '$folderText' -Recurse -Force -ErrorAction SilentlyContinue"
        "if ((Test-Path -LiteralPath '$parentText') -and -not (Get-ChildItem -LiteralPath '$parentText' -Force)) {"
        "    Remove-Item -LiteralPath '$parentText' -Force -ErrorAction SilentlyContinue"
        "}"
    ) -join "`r`n"
}

function Get-FolderSizeMb {
    param([Parameter(Mandatory)][string]$Path)
    try {
        $bytes = (Get-ChildItem -LiteralPath $Path -Recurse -File -ErrorAction SilentlyContinue |
            Measure-Object -Property Length -Sum).Sum
        if (-not $bytes) { return 0 }
        return [math]::Round($bytes / 1MB)
    } catch { return 0 }
}

function Get-KnownProjectFolders {
    <#
    .SYNOPSIS
        The output folders of every project this machine knows about.

    .DESCRIPTION
        Read from the catalogs, local and shared, purely to *list* them.
        Nothing in this script deletes any of them — that is the point of
        reading them: an uninstaller that leaves gigabytes of a user's
        indexed documents behind without saying where is not finished, and
        one that deletes them is unforgivable.
    #>
    $folders = New-Object System.Collections.Generic.List[string]
    $catalogs = @(Join-Path $LocalFolder "projects.json")

    $settingsPath = Join-Path $LocalFolder "settings.json"
    if (Test-Path -LiteralPath $settingsPath -PathType Leaf) {
        try {
            $settings = Get-Content -LiteralPath $settingsPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($settings.shared_catalog_folder) {
                $catalogs += (Join-Path $settings.shared_catalog_folder "projects.json")
            }
        } catch { }
    }

    foreach ($catalog in $catalogs) {
        if (-not (Test-Path -LiteralPath $catalog -PathType Leaf)) { continue }
        try {
            $entries = Get-Content -LiteralPath $catalog -Raw -Encoding UTF8 | ConvertFrom-Json
            foreach ($entry in @($entries)) {
                if ($entry.output_folder -and -not $folders.Contains($entry.output_folder)) {
                    $folders.Add($entry.output_folder)
                }
            }
        } catch { }
    }
    return $folders
}

function Test-WingetPackageInstalled {
    <#
    .SYNOPSIS
        $true when winget still finds the package on this machine.

    .DESCRIPTION
        The exit code of `winget uninstall` is not enough to report with.
        It answers "did the command succeed", and a user reading the
        summary is asking "is it gone" - two different questions whenever
        the command failed for a reason winget swallowed. Asking the
        machine afterwards answers the one that was asked.
    #>
    param([Parameter(Mandatory)][string]$Id)
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { return $false }
    Invoke-NativeCommand {
        winget list --id $Id -e --disable-interactivity | Out-Null
    }
    return ($LASTEXITCODE -eq 0)
}

function Uninstall-WingetPackage {
    <#
    .SYNOPSIS
        Removes a package through winget. $true when it is gone afterwards.

    .DESCRIPTION
        Twice, and the second attempt is the one that removed Ollama.

        `--silent` asks winget to run the package's own silent uninstall
        command, and a package whose manifest has no working one refuses
        the whole request. Ollama is such a package: three runs in a row
        reported "still installed", and the same command without
        `--silent` printed "Successfully uninstalled" on the first try.

        `--disable-interactivity` stays on both attempts. It is what
        forbids winget from stopping to ask something — which is the
        promise being kept here — and it is not the flag that was
        breaking the removal.

        The verdict is the machine's, not the exit code's: winget can
        report success for an uninstall that left the package in place.
    #>
    param([Parameter(Mandatory)][string]$Id)
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { return $false }

    Invoke-NativeCommand {
        winget uninstall --id $Id -e --silent --disable-interactivity | Out-Null
    }
    if (-not (Test-WingetPackageInstalled -Id $Id)) { return $true }

    Invoke-NativeCommand {
        winget uninstall --id $Id -e --disable-interactivity | Out-Null
    }
    return (-not (Test-WingetPackageInstalled -Id $Id))
}

function Test-IsElevated {
    <#
    .SYNOPSIS
        $true when this process may remove machine-wide packages.
    #>
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Stop-OllamaProcesses {
    <#
    .SYNOPSIS
        Fecha o servidor e o aplicativo de bandeja do Ollama.

    .DESCRIPTION
        The Ollama uninstaller cannot delete files that are open, and the
        server is normally running: Windows starts the tray application at
        logon, and the indexer starts `ollama serve` itself when it needs
        a classification. Asking winget to remove a program while its own
        executable is mapped into a live process is asking for a partial
        removal.

        Politely first, then not: CloseMainWindow gives the tray icon a
        chance to shut the server down in order, and what is still there a
        second later is ended.
    #>
    $names = @("ollama app", "ollama")

    foreach ($name in $names) {
        foreach ($process in (Get-Process -Name $name -ErrorAction SilentlyContinue)) {
            try { $process.CloseMainWindow() | Out-Null } catch { }
        }
    }

    Start-Sleep -Seconds 2

    foreach ($name in $names) {
        foreach ($process in (Get-Process -Name $name -ErrorAction SilentlyContinue)) {
            try {
                Stop-Process -Id $process.Id -Force -ErrorAction Stop
                Write-Host ("  closed {0} (pid {1})." -f $process.ProcessName, $process.Id)
            } catch {
                Write-Host ("  could not close {0} (pid {1})." -f $process.ProcessName, $process.Id) -ForegroundColor Yellow
            }
        }
    }
}

function Invoke-ElevatedWingetUninstall {
    <#
    .SYNOPSIS
        Removes several packages in one elevated pass. $true if the
        elevated process ran at all.

    .DESCRIPTION
        Tesseract, Ghostscript and Python install for the whole machine,
        and this uninstaller inherits the installation's privileges -
        which, for the per-user install that is the default, are none.
        Without elevation winget refuses every one of them and the
        uninstaller reports a clean run having removed nothing. That is
        what a real user saw.

        One elevated process for the whole list, not one per package: the
        UAC prompt is the expensive part, and four of them for one
        decision the person already made is four chances to give up
        halfway.

        The command is passed base64-encoded because it crosses a process
        boundary as a single string, and package ids are the kind of thing
        that eventually contains a character the quoting rules disagree
        about.
    #>
    param([Parameter(Mandatory)][string[]]$Ids)
    $lines = $Ids | ForEach-Object {
        # As duas variantes, pelo mesmo motivo de `Uninstall-WingetPackage`:
        # um pacote sem comando de desinstalação silenciosa no manifesto
        # recusa `--silent` inteiro. A segunda linha não faz nada quando a
        # primeira funcionou — winget não encontra o pacote e sai.
        "winget uninstall --id $_ -e --silent --disable-interactivity | Out-Null; " +
        "winget uninstall --id $_ -e --disable-interactivity | Out-Null"
    }
    $encoded = [Convert]::ToBase64String(
        [Text.Encoding]::Unicode.GetBytes(($lines -join "; ")))
    try {
        Start-Process -FilePath "powershell.exe" -Verb RunAs -WindowStyle Hidden -Wait `
            -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", $encoded) | Out-Null
        return $true
    } catch {
        # Declining the UAC prompt lands here. It is an answer, not a
        # failure: nothing was removed and the summary will say so.
        Write-Host "  administrator rights were declined." -ForegroundColor Yellow
        return $false
    }
}

# --- 0. What is on this machine ---------------------------------------------

if ($DryRunContract) { return }

Write-Host "=== GClaude Indexer Uninstaller ===" -ForegroundColor Cyan
Write-Host "Project folder (synced, never touched): $ProjectRoot"
Write-Host "This machine's local folder:            $LocalFolder"
if ($WhatIfOnly) {
    Write-Host ""
    Write-Host "-WhatIfOnly: listing what would be removed. Nothing will be deleted." -ForegroundColor Yellow
}

$ProjectFolders = Get-KnownProjectFolders
Write-Host ""
Write-Host "Your indexed projects (NEVER removed by this uninstaller):" -ForegroundColor Cyan
if ($ProjectFolders.Count -eq 0) {
    Write-Host "  none recorded in the catalog."
} else {
    foreach ($folder in $ProjectFolders) {
        if (Test-Path -LiteralPath $folder) {
            Write-Host ("  {0}  ({1} MB)" -f $folder, (Get-FolderSizeMb $folder))
        } else {
            Write-Host ("  {0}  (not on this machine)" -f $folder)
        }
    }
    Write-Host "  Delete these yourself if you want to, once you are sure." -ForegroundColor Yellow
}

# Stop the running system first. Every removal below either holds a file
# open or is invalidated by a process that will rewrite it a second later.
$Running = Get-Process -Name "pythonw", "python" -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.StartsWith($LocalFolder, [System.StringComparison]::OrdinalIgnoreCase) }
if ($Running -and -not $WhatIfOnly) {
    Write-Host ""
    Write-Host "The GClaude Indexer server is running. Closing it..." -ForegroundColor Cyan
    try {
        $Running | Stop-Process -Force -ErrorAction Stop
        Start-Sleep -Milliseconds 500
        Write-Host "  closed." -ForegroundColor Green
    } catch {
        Write-Host "  could not close it; close the browser window and run this again." -ForegroundColor Yellow
    }
}

# --- 1. What this installation owns -----------------------------------------

if (Confirm-Step -Title "Desktop shortcuts" -Detail "GClaude Indexer, (CPU sensor) and (uninstall).") {
    foreach ($name in @(
        "GClaude Indexer.lnk",
        "GClaude Indexer (CPU sensor).lnk",
        "GClaude Indexer (uninstall).lnk"
    )) {
        Remove-ItemSafely -Path (Join-Path $DesktopFolder $name) -Label "shortcut: $name" | Out-Null
    }
} else { $Kept.Add("desktop shortcuts") }

$VenvFolder = Join-Path $LocalFolder "venv"
if (Confirm-Step -Title "Python virtual environment" `
        -Detail ("$VenvFolder ({0} MB) — every Python package this system installed." -f (Get-FolderSizeMb $VenvFolder))) {
    Remove-ItemSafely -Path $VenvFolder -Label "virtual environment" | Out-Null
} else { $Kept.Add("virtual environment") }

$LibFolder = Join-Path $LocalFolder "lib"
if (Confirm-Step -Title "Sensor libraries (LibreHardwareMonitor + .NET shims)" `
        -Detail "$LibFolder — only this system reads them.") {
    Remove-ItemSafely -Path $LibFolder -Label "sensor libraries" | Out-Null
} else { $Kept.Add("sensor libraries") }

# The unpacked Ghostscript, as opposed to a system-wide one: this copy was
# put here by install.ps1 and nothing else on the machine knows about it,
# so it is not a shared dependency and is offered here rather than below.
$LocalGhostscript = Join-Path $LocalFolder "gs"
if (Test-Path -LiteralPath $LocalGhostscript) {
    if (Confirm-Step -Title "Ghostscript unpacked into this system's own folder" `
            -Detail ("$LocalGhostscript ({0} MB) — this copy is private to GClaude Indexer." -f (Get-FolderSizeMb $LocalGhostscript))) {
        if (Remove-ItemSafely -Path $LocalGhostscript -Label "local Ghostscript") {
            $binFolder = Join-Path $LocalGhostscript "bin"
            if (Remove-PathEntry -Folder $binFolder) {
                Write-Host "  removed from PATH: $binFolder" -ForegroundColor Green
                Publish-EnvironmentChange
            }
        }
    } else { $Kept.Add("local Ghostscript") }
}

# What the program itself downloaded on demand into this machine's
# private folder - the portable LibreOffice, ffmpeg, whisper.cpp and its
# models, and the OCR languages (`components.py`). All of it belongs to this
# installation, is pinned by SHA-256 and is downloaded again the next time it
# is needed, so it goes like the virtual environment. It can be several
# gigabytes, which is why the size is shown before the question. Also what an
# interrupted download left behind (`.part`, `.extracting`, the renamed `.msi`).
$DownloadedPaths = @()
foreach ($name in @("libreoffice", "ffmpeg", "whisper-cpp", "whisper-models", "tessdata")) {
    foreach ($candidate in @($name, "$name.part", "$name.extracting", "$name.msi")) {
        $path = Join-Path $LocalFolder $candidate
        if (Test-Path -LiteralPath $path) { $DownloadedPaths += $path }
    }
}
if ($DownloadedPaths.Count -gt 0) {
    $DownloadedMb = 0
    foreach ($path in $DownloadedPaths) { $DownloadedMb += Get-FolderSizeMb $path }
    if (Confirm-Step -Title "Downloaded components (LibreOffice, ffmpeg, Whisper, OCR languages)" `
            -Detail ("$LocalFolder ({0} MB) - private copies this system downloaded; downloaded again if ever needed." -f $DownloadedMb)) {
        foreach ($path in $DownloadedPaths) {
            Remove-ItemSafely -Path $path -Label ("downloaded component: " + (Split-Path -Leaf $path)) | Out-Null
        }
    } else { $Kept.Add("downloaded components") }
}

# Two groups, deliberately separate, because they answer to different
# questions. What this installation left behind is rubbish once the
# program is gone. What the user built is not, and it used to be swept up
# with the rubbish: a real uninstall took `projects.json` with it, and the
# owner lost the list of every collection they had indexed. The
# collections survived — they live in their own output folders — but
# finding them again meant remembering where each one was.
#
# Installation state: regenerated on the next run, worth nothing to keep.
if (Confirm-Step -Title "Installation state (caches, logs, helper)" `
        -Detail ("$LocalFolder — tools.json, the requirements hash, the sensor snapshot " +
                 "and the server log. All of it is rebuilt automatically.")) {
    # One by one rather than the folder wholesale: something above may
    # have been kept, and this must not take it with it.
    foreach ($name in @(
        "tools.json", "sincronizacao.json", "requirements.sha256",
        "sensor_snapshot.json", "sensor_helper_status.txt", "servidor.log", "helper",
        # The staging of the sensor reader and the command the search
        # launchers call: both rebuilt by the program or its installer.
        "sensor-staging", "search.cmd",
        # The log of the Ollama server the app starts, and the journal
        # and the postponed answer of the output-folder relocation
        # (`relocation.py`). Without the program, none of them means anything.
        "ollama-serve.log", "relocation.json", "relocation-postponed.json"
    )) {
        $path = Join-Path $LocalFolder $name
        if (Test-Path -LiteralPath $path) {
            Remove-ItemSafely -Path $path -Label "installation state: $name" | Out-Null
        }
    }
} else { $Kept.Add("installation state") }

# The sensor reader's folder under `Program Files`. The installer put it
# there as administrator, so removing it needs an administrator too:
# Windows asks once. Declined, the folder stays and the summary says so.
$SensorProgramFiles = if ($env:ProgramW6432) { $env:ProgramW6432 } else { $env:ProgramFiles }
$SensorRuntimeParent = Join-Path $SensorProgramFiles "GClaudeIndexer"
$SensorRuntimeFolder = Join-Path $SensorRuntimeParent "sensor"
if (Test-Path -LiteralPath $SensorRuntimeFolder) {
    if (Confirm-Step -Title "Sensor reader (administrator folder)" `
            -Detail "$SensorRuntimeFolder. Windows asks for administrator to remove it.") {
        if (Test-IsElevated) {
            Remove-ItemSafely -Path $SensorRuntimeFolder -Label "sensor reader" | Out-Null
        } else {
            $removal = Get-SensorRuntimeRemovalScript -Folder $SensorRuntimeFolder -Parent $SensorRuntimeParent
            $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($removal))
            try {
                Start-Process -FilePath "powershell.exe" -Verb RunAs -WindowStyle Hidden -Wait `
                    -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", $encoded) | Out-Null
            } catch {
                Write-Host "  administrator rights were declined." -ForegroundColor Yellow
            }
            if (Test-Path -LiteralPath $SensorRuntimeFolder) {
                $Kept.Add("sensor reader ($SensorRuntimeFolder)")
            } else {
                $Removed.Add("sensor reader")
                Write-Host "  removed: $SensorRuntimeFolder" -ForegroundColor Green
            }
        }
    } else { $Kept.Add("sensor reader") }
}

# Your own data: the list of what you indexed, and where your shared
# catalogue lives. Kept by every mode except an explicit -RemoveUserData.
if (Confirm-Step -IsUserData -Title "Your project list and settings" `
        -Detail ("$LocalFolder — projects.json (every collection you have opened), " +
                 "sets.json (your sets of projects) and " +
                 "settings.json. Removing this does NOT delete a single document: your " +
                 "collections stay in their own output folders. What you lose is the list, " +
                 "and with it the need to find each folder by hand again.")) {
    foreach ($name in @("projects.json", "sets.json", "settings.json")) {
        $path = Join-Path $LocalFolder $name
        if (Test-Path -LiteralPath $path) {
            Remove-ItemSafely -Path $path -Label "your data: $name" | Out-Null
        }
    }
} else { $Kept.Add("your project list and settings") }

# The folder itself, only when nothing at all was kept inside it.
if ((Test-Path -LiteralPath $LocalFolder) -and
    -not (Get-ChildItem -LiteralPath $LocalFolder -Force -ErrorAction SilentlyContinue)) {
    Remove-ItemSafely -Path $LocalFolder -Label "local folder" | Out-Null
}

# The environment variables install.ps1 wrote for Ollama's benefit. Removed
# only when they still hold the values this installation set: a user who
# changed one afterwards meant it, and it is not this script's to undo.
$OllamaSettings = [ordered]@{
    "OLLAMA_MAX_LOADED_MODELS" = "1"
    "OLLAMA_NUM_PARALLEL"      = "1"
    # On AMD RX 5000/6000 the installer writes "0" and "f16"
    # instead (flash attention off, measured 2x faster prompt reading).
    "OLLAMA_FLASH_ATTENTION"   = @("1", "0")
    "OLLAMA_KV_CACHE_TYPE"     = @("q8_0", "f16")
    "OLLAMA_GPU_OVERHEAD"      = "0"
    "OLLAMA_KEEP_ALIVE"        = "30m"
    "LLAMA_ARG_CACHE_RAM"      = "0"
}
$OllamaSettingsRecord = Join-Path $LocalFolder "ollama_settings.txt"
$RecordedSettings = Get-RecordedOllamaSettings -RecordPath $OllamaSettingsRecord
$OwnedVariables = @($OllamaSettings.Keys | Where-Object {
    Test-InstallerValue -Name $_ -Value ([Environment]::GetEnvironmentVariable($_, "User")) `
        -Defaults @($OllamaSettings[$_]) -Recorded $RecordedSettings
})
$SettingsKept = $false
if ($OwnedVariables.Count -gt 0) {
    if (Confirm-Step -Title "Ollama environment variables set by the installer" `
            -Detail ($OwnedVariables -join ", ")) {
        foreach ($name in $OwnedVariables) {
            try {
                [Environment]::SetEnvironmentVariable($name, $null, "User")
                $Removed.Add("environment variable: $name")
                Write-Host "  removed: $name" -ForegroundColor Green
            } catch {
                Write-Host "  could not remove $name ($($_.Exception.Message))." -ForegroundColor Yellow
            }
        }
        Publish-EnvironmentChange
    } else { $SettingsKept = $true; $Kept.Add("Ollama environment variables") }
}
if (-not $WhatIfOnly -and -not $SettingsKept) {
    Remove-Item -LiteralPath $OllamaSettingsRecord -Force -ErrorAction SilentlyContinue
}

# --- 2. Shared dependencies -------------------------------------------------

# The models first, while Ollama is still installed: they are removed by
# name, through it. Only the ones the installer noted as its own downloads
# (`pulled_models.txt`); a model that was already on the machine, or that
# the person downloaded later, is never touched, and the model store is
# never deleted as a folder. With no note (an installation from before the
# note existed) nothing is removed.
$ModelRecord = Join-Path $LocalFolder "pulled_models.txt"
$RecordedModels = @(Get-RecordedModels -RecordPath $ModelRecord)
if ($RecordedModels.Count -gt 0) {
    if (Confirm-Step -Title "Classification models this installer downloaded" `
            -Detail ("{0}. Re-downloading takes hours. Any other Ollama model is left alone." -f ($RecordedModels -join ", ")) `
            -IsSharedDependency -Component "models") {
        $OllamaForModels = Get-Command "ollama" -ErrorAction SilentlyContinue
        if ($OllamaForModels) {
            $NotRemoved = @(Remove-RecordedModels -OllamaPath $OllamaForModels.Source -Models $RecordedModels)
            if ($NotRemoved.Count -eq 0) {
                Remove-Item -LiteralPath $ModelRecord -Force -ErrorAction SilentlyContinue
            } else {
                Set-Content -LiteralPath $ModelRecord -Value $NotRemoved -Encoding UTF8 -ErrorAction SilentlyContinue
                $Kept.Add("models not removed: $($NotRemoved -join ', ')")
            }
        } else {
            Write-Host "  Ollama was not found, so its models cannot be removed by name. Nothing was deleted." -ForegroundColor Yellow
            $Kept.Add("Ollama models")
        }
    } else { $Kept.Add("Ollama models") }
} elseif (Test-Path -LiteralPath (Join-Path $env:USERPROFILE ".ollama\models")) {
    Write-Host ""
    Write-Host "Ollama models: none is noted as downloaded by this installer, so none is removed." -ForegroundColor Cyan
    Write-Host "  To remove one yourself: ollama list, then ollama rm <name>."
}
# The note was the last thing in the local folder when everything else went.
if ((Test-Path -LiteralPath $LocalFolder) -and
    -not (Get-ChildItem -LiteralPath $LocalFolder -Force -ErrorAction SilentlyContinue)) {
    Remove-ItemSafely -Path $LocalFolder -Label "local folder" | Out-Null
}

Write-Host ""
Write-Host "--- Shared programs ---" -ForegroundColor Cyan
Write-Host "These were installed for GClaude Indexer but are ordinary programs."
Write-Host "Other software on this machine may be using them. Each is asked separately."

$SharedDependencies = @(
    @{
        Title = "Tesseract OCR"
        Detail = "The OCR engine. Also used by other scanning and PDF tools."
        Command = "tesseract"
        WingetId = "UB-Mannheim.TesseractOCR"
        Component = "tesseract"
    },
    @{
        Title = "Ghostscript (system-wide install)"
        Detail = "PDF/PostScript processing. Used by many PDF and printing tools."
        Command = "gswin64c"
        WingetId = "ArtifexSoftware.GhostScript"
        Component = "ghostscript"
    },
    @{
        Title = "Ollama"
        Detail = "The local model server. Removing it does NOT remove the downloaded models — that is the next question."
        Command = "ollama"
        WingetId = "Ollama.Ollama"
        Component = "ollama"
    },
    @{
        # Offered by winget id rather than by looking for `python` on PATH:
        # this is specifically the 3.14 the installer may have put here, and
        # a machine can easily have three other Pythons that must not be
        # matched by a `Get-Command python`.
        Title = "Python 3.14 (the version this installer may have added)"
        Detail = "The interpreter. Almost certainly used by other things on this machine — say no unless you are sure."
        Command = $null
        WingetId = "Python.Python.3.14"
        Component = "python"
    }
)

# Decide everything first, remove afterwards. The removal needs
# administrator rights that this process does not have, and collecting
# the answers before asking for them turns four UAC prompts into one.
$Approved = New-Object System.Collections.Generic.List[hashtable]

foreach ($dependency in $SharedDependencies) {
    if ($dependency.Command) {
        $found = Get-Command $dependency.Command -ErrorAction SilentlyContinue
        if (-not $found) {
            Write-Host ""
            Write-Host ("{0}: not installed (nothing to remove)." -f $dependency.Title)
            continue
        }
    }
    if (Confirm-Step -Title $dependency.Title -Detail $dependency.Detail `
            -IsSharedDependency -Component $dependency.Component) {
        $Approved.Add($dependency)
    } else { $Kept.Add($dependency.Title) }
}

if ($Approved.Count -gt 0) {
    Write-Host ""
    Write-Host "Removing shared packages through winget..." -ForegroundColor Cyan

    if ($Approved | Where-Object { $_.Component -eq "ollama" }) {
        Stop-OllamaProcesses
    }

    # First pass without elevation, and that order is the fix.
    #
    # The previous version elevated everything at once, and a real run
    # showed what that costs: Tesseract, which installs for the whole
    # machine, was removed; Ollama and Python, which install into the
    # user's own profile, came back "still installed" and the person had
    # to remove Ollama by hand. An elevated winget is the wrong context
    # for a package that belongs to the user's profile.
    #
    # So: ask as the user first, which is the right context for the
    # user's own packages, and elevate afterwards only for what is
    # actually left. Nothing is lost either way — a machine-wide package
    # simply fails this pass and is picked up by the next.
    foreach ($dependency in $Approved) {
        Uninstall-WingetPackage -Id $dependency.WingetId | Out-Null
    }

    $StillThere = @($Approved | Where-Object { Test-WingetPackageInstalled -Id $_.WingetId })

    if ($StillThere.Count -gt 0 -and -not (Test-IsElevated)) {
        Write-Host "  what is left is installed for the whole machine; asking for administrator rights."
        Invoke-ElevatedWingetUninstall -Ids @($StillThere | ForEach-Object { $_.WingetId }) | Out-Null
    }

    # Report what the machine says, not what the command returned.
    foreach ($dependency in $Approved) {
        if (Test-WingetPackageInstalled -Id $dependency.WingetId) {
            Write-Host ("  {0}: still installed. Remove it from Settings > Apps > Installed apps." -f $dependency.Title) -ForegroundColor Yellow
        } else {
            $Removed.Add($dependency.Title)
            Write-Host ("  {0}: removed." -f $dependency.Title) -ForegroundColor Green
        }
    }
}

# --- 3. Summary --------------------------------------------------------------

Write-Host ""
Write-Host "=== Summary ===" -ForegroundColor Cyan
if ($WhatIfOnly) {
    Write-Host "Nothing was removed (-WhatIfOnly)."
    Write-Host "Run without that switch to be asked about each item."
} else {
    if ($Removed.Count -eq 0) {
        Write-Host "Nothing was removed."
    } else {
        Write-Host "Removed:" -ForegroundColor Green
        foreach ($item in $Removed) { Write-Host "  - $item" }
    }
    if ($Kept.Count -gt 0) {
        Write-Host "Kept:" -ForegroundColor Yellow
        foreach ($item in $Kept) { Write-Host "  - $item" }
    }
}

Write-Host ""
Write-Host "The project folder itself ($ProjectRoot) was not touched." -ForegroundColor Cyan
Write-Host "It is synced by Google Drive: delete it there if you want it gone from every computer,"
Write-Host "and remember that doing so removes it for the other machines too."
if ($ProjectFolders.Count -gt 0) {
    Write-Host ""
    Write-Host "Your indexed projects are still where they were, listed at the top of this run." -ForegroundColor Cyan
}
