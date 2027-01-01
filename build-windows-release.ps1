[CmdletBinding()]
param(
    [string]$EngineRepositoryPath = "",
    [string]$OutputDirectory = "",
    [string]$ModelPath = "",
    [string]$EngineVersion = "0.1.0-preview.9",
    [switch]$ForceEngineBuild,
    [switch]$IncludeCustomEngine,
    [ValidateRange(1, 64)]
    [int]$Jobs = [Math]::Min(4, [Math]::Max(1, [Environment]::ProcessorCount))
)

$ErrorActionPreference = "Stop"
$AppRoot = $PSScriptRoot
$BuildLogPath = Join-Path $AppRoot "build-windows-release.log"

# Keep a durable transcript of the entire combined build, including native
# compiler output and failures from the nested inference-engine build script.
try {
    Start-Transcript -LiteralPath $BuildLogPath -Force | Out-Null
    Write-Host "Build log: $BuildLogPath" -ForegroundColor Cyan
}
catch {
    Write-Warning "Could not start the build transcript at $BuildLogPath. $($_.Exception.Message)"
}

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][string]$Executable,
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [Parameter(Mandatory = $true)][string]$WorkingDirectory
    )
    Write-Host ""
    Write-Host ("> " + $Executable + " " + ($Arguments -join " ")) -ForegroundColor Cyan
    Push-Location $WorkingDirectory
    try {
        & $Executable @Arguments
        if ($LASTEXITCODE -ne 0) {
            throw "$Executable failed with exit code $LASTEXITCODE."
        }
    }
    finally {
        Pop-Location
    }
}

function Initialize-VisualStudioEnvironment {
    if ((Get-Command cl -ErrorAction SilentlyContinue) -and (Get-Command link -ErrorAction SilentlyContinue)) {
        return
    }
    $programFilesX86 = [Environment]::GetEnvironmentVariable("ProgramFiles(x86)")
    $vswhere = Join-Path $programFilesX86 "Microsoft Visual Studio\Installer\vswhere.exe"
    if (-not (Test-Path $vswhere)) {
        throw "Visual Studio Build Tools were not found. Install Visual Studio 2022 or newer with the Desktop development with C++ workload."
    }
    $installation = (& $vswhere -latest -products "*" -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath | Select-Object -First 1)
    if ([string]::IsNullOrWhiteSpace($installation)) {
        throw "The Visual Studio C++ x64 build tools are missing. Install the Desktop development with C++ workload."
    }
    $developerCommand = Join-Path $installation "Common7\Tools\VsDevCmd.bat"
    if (-not (Test-Path $developerCommand)) {
        throw "Visual Studio developer environment setup was not found at $developerCommand."
    }
    $commandLine = 'call "' + $developerCommand + '" -arch=x64 -host_arch=x64 >nul && set'
    $environmentLines = & $env:ComSpec /d /c $commandLine
    if ($LASTEXITCODE -ne 0) {
        throw "Visual Studio could not initialize its x64 compiler environment."
    }
    foreach ($line in $environmentLines) {
        $separator = $line.IndexOf("=")
        if ($separator -gt 0 -and -not $line.StartsWith("=")) {
            $name = $line.Substring(0, $separator)
            $value = $line.Substring($separator + 1)
            [Environment]::SetEnvironmentVariable($name, $value, "Process")
        }
    }
    if (-not (Get-Command cl -ErrorAction SilentlyContinue) -or -not (Get-Command link -ErrorAction SilentlyContinue)) {
        throw "Visual Studio did not expose cl.exe and link.exe after initialization."
    }
}

function Select-EngineRepository {
    $parent = Split-Path -Parent $AppRoot
    foreach ($candidate in @(
        (Join-Path $parent "NEW_1-main"),
        (Join-Path $parent "NEW_1"),
        (Join-Path $parent "NEW_1-tested-source\NEW_1-main")
    )) {
        # Windows PowerShell 5.1 requires line continuations to end with the
        # operator; keep each source check independent to avoid parser ambiguity.
        $isCurrentSource = Test-Path -LiteralPath (Join-Path $candidate "tools\build_windows_runtime.ps1") -PathType Leaf
        if ($isCurrentSource) {
            $isCurrentSource = Test-Path -LiteralPath (Join-Path $candidate "tools\validate_real_model.py") -PathType Leaf
        }
        if ($isCurrentSource) {
            $isCurrentSource = Test-Path -LiteralPath (Join-Path $candidate "tests\test_packaged_server.py") -PathType Leaf
        }
        if ($isCurrentSource) {
            $isCurrentSource = Test-Path -LiteralPath (Join-Path $candidate "tests\fake_inference_daemon.cpp") -PathType Leaf
        }
        if ($isCurrentSource) {
            $isCurrentSource = [bool](Select-String -LiteralPath (Join-Path $candidate "src\model\qwen35_config.cpp") -SimpleMatch 'get_unsigned(key("full_attention_interval")).value_or(4)' -Quiet -ErrorAction SilentlyContinue)
        }
        if ($isCurrentSource) {
            return (Resolve-Path $candidate).Path
        }
    }

    Add-Type -AssemblyName System.Windows.Forms
    $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
    $dialog.Description = "Select the extracted NEW_1 inference engine source folder."
    $dialog.ShowNewFolderButton = $false
    if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
        throw "No inference engine source folder was selected."
    }
    $selected = (Resolve-Path $dialog.SelectedPath).Path
    if (-not (Test-Path (Join-Path $selected "tools\build_windows_runtime.ps1"))) {
        throw "The selected folder is not the updated NEW_1 source folder. Its tools\build_windows_runtime.ps1 file is missing."
    }
    return $selected
}

function Select-QwenModelPath {
    if ([string]::IsNullOrWhiteSpace($ModelPath)) {
        Add-Type -AssemblyName System.Windows.Forms
        $dialog = New-Object System.Windows.Forms.OpenFileDialog
        $dialog.Title = "Select the Qwen3.5 0.8B GGUF for the release acceptance test"
        $dialog.Filter = "GGUF model (*.gguf)|*.gguf"
        $dialog.Multiselect = $false
        if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
            throw "A Qwen3.5 0.8B GGUF is required for the release acceptance test."
        }
        $ModelPath = $dialog.FileName
    }
    $resolved = (Resolve-Path -LiteralPath $ModelPath -ErrorAction Stop).Path
    if (-not (Test-Path -LiteralPath $resolved -PathType Leaf)) {
        throw "The selected Qwen model path is not a file."
    }
    return $resolved
}

if ($env:OS -ne "Windows_NT" -or -not [Environment]::Is64BitOperatingSystem) {
    throw "This build launcher must run on 64-bit Windows."
}
Initialize-VisualStudioEnvironment

$pythonCommand = Get-Command python -ErrorAction SilentlyContinue
$nodeCommand = Get-Command node -ErrorAction SilentlyContinue
$npmCommand = Get-Command npm -ErrorAction SilentlyContinue
$rustcCommand = Get-Command rustc -ErrorAction SilentlyContinue
$cargoCommand = Get-Command cargo -ErrorAction SilentlyContinue
if (-not $pythonCommand) { throw "Python 3.11+ was not found on PATH." }
if (-not $nodeCommand -or -not $npmCommand) { throw "Node.js 22.12+ and npm were not found on PATH." }
if (-not $rustcCommand -or -not $cargoCommand) { throw "Rust 1.94+ (rustc and cargo) was not found. Install it using rustup." }

& python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
if ($LASTEXITCODE -ne 0) { throw "Python 3.11 or newer is required." }

$nodeVersionText = (& node --version).Trim().TrimStart("v")
if ([version]$nodeVersionText -lt [version]"22.12.0") {
    throw "Node.js 22.12 or newer is required; found $nodeVersionText."
}
$rustVersionText = (& rustc --version | Select-Object -First 1)
if ($rustVersionText -notmatch 'rustc ([0-9]+\.[0-9]+\.[0-9]+)') {
    throw "Could not determine the installed Rust version."
}
if ([version]$Matches[1] -lt [version]"1.94.0") {
    throw "Rust 1.94 or newer is required; found $($Matches[1])."
}
$rustHost = (& rustc -vV | Where-Object { $_ -like "host: *" } | Select-Object -First 1)
if ($rustHost -ne "host: x86_64-pc-windows-msvc") {
    throw "Rust must use the x86_64-pc-windows-msvc host toolchain. Current value: $rustHost"
}

if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
    $OutputDirectory = Join-Path $AppRoot "release-output"
}
$OutputDirectory = [IO.Path]::GetFullPath($OutputDirectory)
New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null

$LlamaCppRelease = "b13382"
$LlamaCppArchiveName = "llama-b13382-bin-win-cpu-x64.zip"
$LlamaCppArchiveUrl = "https://github.com/ggml-org/llama.cpp/releases/download/$LlamaCppRelease/$LlamaCppArchiveName"
$LlamaCppArchiveSha256 = "20aab477f9245f1924a4daf1f3743b02332351a661ac26da0a2d2ae12c908f68"
$LlamaCppArchiveSize = 27541830
$LlamaCppArchive = Join-Path $OutputDirectory $LlamaCppArchiveName
$LlamaCppResourceDirectory = Join-Path $AppRoot "frontend\src-tauri\resources\llama.cpp"
$LlamaCppManifest = Join-Path $LlamaCppResourceDirectory "bundle-manifest.json"

Write-Host ""
Write-Host "Preparing the bundled llama.cpp CPU runtime ($LlamaCppRelease)." -ForegroundColor Yellow
if (Test-Path -LiteralPath $LlamaCppManifest -PathType Leaf) {
    # A current repository Code ZIP already contains the full pinned runtime.
    # Verify it in place; do not delete it or download a second copy.
    Invoke-Checked "python" @("backend\verify_bundled_runtime.py") $AppRoot
}
else {
    # Compatibility path for a developer checkout predating the repository ZIP
    # payload. The release archive is pinned by both size and SHA-256.
    if (-not (Test-Path -LiteralPath $LlamaCppArchive -PathType Leaf) -or
        (Get-Item -LiteralPath $LlamaCppArchive).Length -ne $LlamaCppArchiveSize -or
        (Get-FileHash -LiteralPath $LlamaCppArchive -Algorithm SHA256).Hash.ToLowerInvariant() -ne $LlamaCppArchiveSha256) {
        Remove-Item -LiteralPath $LlamaCppArchive -Force -ErrorAction SilentlyContinue
        Invoke-WebRequest -Uri $LlamaCppArchiveUrl -OutFile $LlamaCppArchive
    }
    $actualLlamaHash = (Get-FileHash -LiteralPath $LlamaCppArchive -Algorithm SHA256).Hash.ToLowerInvariant()
    $actualLlamaSize = (Get-Item -LiteralPath $LlamaCppArchive).Length
    if ($actualLlamaSize -ne $LlamaCppArchiveSize -or $actualLlamaHash -ne $LlamaCppArchiveSha256) {
        throw "The llama.cpp CPU runtime download failed its pinned size or SHA-256 verification."
    }

    if (Test-Path -LiteralPath $LlamaCppResourceDirectory) {
        Remove-Item -LiteralPath $LlamaCppResourceDirectory -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $LlamaCppResourceDirectory | Out-Null
    Expand-Archive -LiteralPath $LlamaCppArchive -DestinationPath $LlamaCppResourceDirectory -Force

    Invoke-Checked "python" @(
        "backend\verify_bundled_runtime.py",
        "--write-manifest",
        "--archive-sha256", $LlamaCppArchiveSha256,
        "--archive-size", [string]$LlamaCppArchiveSize
    ) $AppRoot
}


function Test-EnginePackage {
    param([string]$PackageDirectory, [string]$ArchivePath)

    try {
        $manifestPath = Join-Path $PackageDirectory "runtime-manifest.json"
        if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { return $false }
        if (-not (Test-Path -LiteralPath $ArchivePath -PathType Leaf)) { return $false }
        if ((Get-Item -LiteralPath $ArchivePath).Length -lt 1024) { return $false }

        $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
        if ($manifest.format_version -ne 1) { return $false }
        if ($manifest.engine -ne "custom-inference-engine") { return $false }
        if ($manifest.version -ne $EngineVersion) { return $false }
        if ($manifest.platform -ne "windows-x64") { return $false }
        if ($manifest.backend -ne "cpu") { return $false }
        if ($manifest.model -ne "qwen3.5-0.8b") { return $false }
        if ($manifest.max_context -ne 32768) { return $false }
        if (@($manifest.files.PSObject.Properties.Name).Count -ne 2) { return $false }
        foreach ($name in @("inference_daemon.exe", "inference_server.exe")) {
            $binary = Join-Path $PackageDirectory "bin\$name"
            if (-not (Test-Path -LiteralPath $binary -PathType Leaf)) { return $false }
            $entryProperty = $manifest.files.PSObject.Properties[$name]
            if (-not $entryProperty) { return $false }
            $entry = $entryProperty.Value
            $actualHash = (Get-FileHash -LiteralPath $binary -Algorithm SHA256).Hash.ToLowerInvariant()
            $actualSize = (Get-Item -LiteralPath $binary).Length
            if ($actualHash -ne $entry.sha256 -or $actualSize -ne $entry.size) { return $false }
        }
        return $true
    }
    catch {
        return $false
    }
}

$appSourcePath = Join-Path $AppRoot "frontend\src\App.jsx"
$hasAdvancedToggle = [bool](Select-String -LiteralPath $appSourcePath -SimpleMatch "Close Advanced" -Quiet)
$hasCustomEngineSelector = [bool](Select-String -LiteralPath $appSourcePath -SimpleMatch "Custom inference engine" -Quiet)
$hasPackageFilePicker = [bool](Select-String -LiteralPath $appSourcePath -SimpleMatch 'extensions: ["zip"]' -Quiet)
if (-not ($hasAdvancedToggle -and $hasCustomEngineSelector -and $hasPackageFilePicker)) {
    throw "This Workspace source is missing the simplified custom inference ZIP picker. Use the current main branch source."
}

$EngineOutput = Join-Path $OutputDirectory "engine"
$EnginePackageDirectory = Join-Path $EngineOutput "package-windows-x64-$EngineVersion"
$EngineZip = Join-Path $EngineOutput "inference-runtime-windows-x64-$EngineVersion.zip"

if ($IncludeCustomEngine) {
if ([string]::IsNullOrWhiteSpace($EngineRepositoryPath)) {
    $EngineRepositoryPath = Select-EngineRepository
}
else {
    $EngineRepositoryPath = (Resolve-Path $EngineRepositoryPath).Path
}
$EngineBuilder = Join-Path $EngineRepositoryPath "tools\build_windows_runtime.ps1"
if (-not (Test-Path -LiteralPath $EngineBuilder -PathType Leaf)) {
    throw "The engine build script was not found: $EngineBuilder"
}
$requiredEngineFiles = @(
    "tools\inference_server.py",
    "tools\validate_real_model.py",
    "tests\test_packaged_server.py",
    "tests\fake_inference_daemon.cpp",
    "src\model\qwen35_config.cpp",
    "tests\test_qwen35_config.cpp"
)
foreach ($relativePath in $requiredEngineFiles) {
    if (-not (Test-Path -LiteralPath (Join-Path $EngineRepositoryPath $relativePath) -PathType Leaf)) {
        throw "The selected NEW_1 source is incomplete or outdated: $relativePath is missing."
    }
}
if (-not (Select-String -LiteralPath (Join-Path $EngineRepositoryPath "src\model\qwen35_config.cpp") -SimpleMatch 'get_unsigned(key("full_attention_interval")).value_or(4)' -Quiet)) {
    throw "The selected NEW_1 source does not contain the Qwen3.5 GGUF metadata compatibility fix. Download the latest main ZIP."
}
if (-not (Select-String -LiteralPath (Join-Path $EngineRepositoryPath "src\model\qwen35_config.cpp") -SimpleMatch 'const auto recurrent = file.get_boolean_array' -Quiet)) {
    throw "The selected NEW_1 source has an invalid Qwen3.5 metadata declaration. Download the latest main ZIP."
}
if (-not (Select-String -LiteralPath (Join-Path $EngineRepositoryPath "tools\inference_server.py") -SimpleMatch 'ready.rstrip(b"\r\n") != b"READY"' -Quiet)) {
    throw "The selected NEW_1 source does not contain the Windows CRLF daemon-handshake fix. Download the latest main ZIP."
}

# Always rebuild the engine from the selected source. A package with a matching
# version and hash may still have been produced from different source; reusing it
# would allow an unverified binary to bypass the current acceptance checks.
Write-Host ""
Write-Host "Step 1/6: Build, test and package the Custom Inference Engine from current source." -ForegroundColor Yellow
& $EngineBuilder -Version $EngineVersion -OutputDirectory $EngineOutput -Jobs $Jobs
if (-not (Test-EnginePackage -PackageDirectory $EnginePackageDirectory -ArchivePath $EngineZip)) {
    throw "The engine build completed without a matching, SHA-256-verified runtime package."
}

}
else {
    Write-Host ""
    Write-Host "Building the custom-default Workspace with llama.cpp CPU available only for manual comparison. No prebuilt custom-engine package or model file is bundled." -ForegroundColor Green
}


Write-Host "Step 1/4: Prepare Workspace Python environment." -ForegroundColor Yellow
$BackendDirectory = Join-Path $AppRoot "backend"
$VenvDirectory = Join-Path $BackendDirectory ".venv"
$VenvPython = Join-Path $VenvDirectory "Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Invoke-Checked "python" @("-m", "venv", $VenvDirectory) $AppRoot
}
Invoke-Checked $VenvPython @("-m", "pip", "install", "-r", (Join-Path $BackendDirectory "requirements-build.txt")) $AppRoot

Write-Host ""
Write-Host "Step 2/4: Run the complete Workspace backend test suite in an isolated app-data profile." -ForegroundColor Yellow
# Tests must never inherit the developer's real saved runtime provider, installed
# custom engine, managed-process state, models, or MCP configuration.
$OriginalLocalAppData = [Environment]::GetEnvironmentVariable("LOCALAPPDATA", "Process")
$TestLocalAppData = Join-Path ([IO.Path]::GetTempPath()) ("Local-AI-Workspace-Release-Tests-" + [guid]::NewGuid().ToString("N"))
try {
    New-Item -ItemType Directory -Force -Path $TestLocalAppData | Out-Null
    $env:LOCALAPPDATA = $TestLocalAppData
    Invoke-Checked $VenvPython @("-m", "unittest", "discover", "-s", (Join-Path $BackendDirectory "tests"), "-v") $AppRoot
}
finally {
    if ($null -eq $OriginalLocalAppData) {
        Remove-Item Env:LOCALAPPDATA -ErrorAction SilentlyContinue
    }
    else {
        $env:LOCALAPPDATA = $OriginalLocalAppData
    }
    Remove-Item -LiteralPath $TestLocalAppData -Recurse -Force -ErrorAction SilentlyContinue
}

if ($IncludeCustomEngine) {
$ModelPath = Select-QwenModelPath
Write-Host ""
Write-Host "Step 4/6: Load the actual Qwen GGUF and generate a real response." -ForegroundColor Yellow
Invoke-Checked $VenvPython @(
    (Join-Path $EngineRepositoryPath "tools\validate_real_model.py"),
    "--server-executable", (Join-Path $EnginePackageDirectory "bin\inference_server.exe"),
    "--daemon-executable", (Join-Path $EnginePackageDirectory "bin\inference_daemon.exe"),
    "--model-path", $ModelPath,
    "--context-length", "10240",
    "--startup-timeout", "600",
    "--generation-timeout", "300"
) $EngineRepositoryPath

}
else {
    Write-Host ""
    Write-Host "Skipping the optional Custom Inference Engine model acceptance test." -ForegroundColor Green
}


$FrontendDirectory = Join-Path $AppRoot "frontend"
Write-Host ""
Write-Host "Step 3/4: Restore frontend dependencies." -ForegroundColor Yellow
Invoke-Checked "npm" @("install", "--no-audit", "--no-fund") $FrontendDirectory

Write-Host ""
Write-Host "Step 4/4: Build the updated AI Workspace Windows installer." -ForegroundColor Yellow

# Bound Cargo parallelism on local Windows builds; use a clean serial retry only
# when a generated Rust build helper exits with STATUS_ACCESS_VIOLATION.
$OriginalCargoBuildJobs = $env:CARGO_BUILD_JOBS
$CargoBuildJobs = [Math]::Max(1, [Math]::Min(2, $Jobs))
$env:CARGO_BUILD_JOBS = $CargoBuildJobs.ToString()
Write-Host "Cargo build parallelism: $CargoBuildJobs job(s)." -ForegroundColor Cyan

try {
    try {
        Invoke-Checked "npm" @("run", "desktop:build") $FrontendDirectory
    }
    catch {
        $initialBuildError = $_
        $accessViolation = $false
        if (Test-Path -LiteralPath $BuildLogPath -PathType Leaf) {
            $accessViolation = [bool](Select-String -LiteralPath $BuildLogPath -Pattern '(?i)(0xC0000005|STATUS_ACCESS_VIOLATION)' -Quiet)
        }
        if (-not $accessViolation) {
            throw $initialBuildError
        }

        Write-Warning "A Cargo/Tauri build helper exited with STATUS_ACCESS_VIOLATION. Cleaning release artifacts and retrying once with one Cargo job."
        Invoke-Checked "cargo" @(
            "clean",
            "--release",
            "--manifest-path", (Join-Path $FrontendDirectory "src-tauri\Cargo.toml")
        ) $FrontendDirectory

        $env:CARGO_BUILD_JOBS = "1"
        Write-Host "Retrying the Tauri release build with Cargo build parallelism: 1 job." -ForegroundColor Yellow
        Invoke-Checked "npm" @("run", "desktop:build") $FrontendDirectory
    }
}
finally {
    if ($null -eq $OriginalCargoBuildJobs) {
        Remove-Item Env:CARGO_BUILD_JOBS -ErrorAction SilentlyContinue
    }
    else {
        $env:CARGO_BUILD_JOBS = $OriginalCargoBuildJobs
    }
}

$NsisDirectory = Join-Path $AppRoot "frontend\src-tauri\target\release\bundle\nsis"
$Installer = Get-ChildItem -LiteralPath $NsisDirectory -Filter "*.exe" -File -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1
if (-not $Installer) {
    throw "Tauri finished without producing an NSIS installer in $NsisDirectory."
}
if ($Installer.Length -lt 1MB) {
    throw "The generated installer is unexpectedly small ($($Installer.Length) bytes)."
}
$InstallerOutput = Join-Path $OutputDirectory "Local-AI-Workspace-Setup.exe"
Copy-Item -LiteralPath $Installer.FullName -Destination $InstallerOutput -Force

if ($IncludeCustomEngine) {
if (-not (Test-EnginePackage -PackageDirectory $EnginePackageDirectory -ArchivePath $EngineZip)) {
    throw "The engine runtime package failed its SHA-256 recheck before final output."
}

}
else {
    Write-Host "The optional engine package is not included in this llama.cpp-only build." -ForegroundColor Green
}


if ($IncludeCustomEngine) {
    $Instructions = @"
Local AI Workspace with optional Custom Inference Engine

1. Install Local-AI-Workspace-Setup.exe.
2. Open Local AI Workspace and go to Settings.
3. The default inference provider is the llama.cpp CPU runtime bundled with the installer.
4. To use the optional engine, open Settings > Advanced and import:
   $EnginePackageDirectory
5. Select Use Custom Inference Engine and load a supported model.

Acceptance-tested model:
$ModelPath

Runtime ZIP:
$EngineZip

The optional engine package and real-model generation were tested. The complete Workspace backend test suite also passed. Model weights are not bundled.
"@
}
else {
    $Instructions = @"
Local AI Workspace (custom inference default)

1. Install Local-AI-Workspace-Setup.exe.
2. Open Local AI Workspace and go to Settings > Advanced.
3. Import a built, supported Windows x64 custom inference engine ZIP package.
4. The custom inference engine is selected by default. Workspace will not redirect its model loads to llama.cpp CPU; an unsupported model or missing custom runtime produces an error.
5. To run llama.cpp CPU for a deliberate comparison, select "Select llama.cpp (manual)" in Settings > Advanced.

This application build includes the separately selectable llama.cpp CPU runtime, but does not bundle a NEW_1 engine package. The NEW_1 source repository ZIP is not itself an importable runtime until its Windows engine package has been built. The complete Workspace backend test suite runs before the installer is created, and the bundled llama.cpp release is verified by SHA-256. Model weights are not bundled.
"@
}
Set-Content -LiteralPath (Join-Path $OutputDirectory "HOW-TO-USE.txt") -Value $Instructions -Encoding UTF8

Write-Host ""
Write-Host "Workspace Windows installer has been built:" -ForegroundColor Green
Write-Host "  Workspace installer: $InstallerOutput"
if ($IncludeCustomEngine) {
    Write-Host "  Optional engine package: $EnginePackageDirectory"
    Write-Host "  Optional engine ZIP:     $EngineZip"
    Write-Host "  Optional engine and real-model acceptance checks passed."
}
else {
    Write-Host "  Inference provider: custom engine (default); llama.cpp is manual-only"
}
Write-Host "  Instructions:        $(Join-Path $OutputDirectory 'HOW-TO-USE.txt')"

try { Stop-Transcript | Out-Null } catch { }
