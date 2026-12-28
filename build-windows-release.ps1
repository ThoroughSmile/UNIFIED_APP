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

Write-Host ""
Write-Host "Preparing the bundled llama.cpp CPU runtime ($LlamaCppRelease)." -ForegroundColor Yellow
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
$llamaServerBinary = Get-ChildItem -LiteralPath $LlamaCppResourceDirectory -Filter "llama-server.exe" -File -Recurse |
    Select-Object -First 1
if (-not $llamaServerBinary) {
    throw "The pinned llama.cpp archive did not contain llama-server.exe."
}
$llamaSignatureStream = [IO.File]::OpenRead($llamaServerBinary.FullName)
try {
    $llamaSignature = New-Object byte[] 2
    [void]$llamaSignatureStream.Read($llamaSignature, 0, 2)
}
finally {
    $llamaSignatureStream.Dispose()
}
if ([Text.Encoding]::ASCII.GetString($llamaSignature) -ne "MZ") {
    throw "The bundled llama-server.exe did not have a valid Windows executable signature."
}
Write-Host "Bundled llama.cpp runtime verified: $($llamaServerBinary.FullName)" -ForegroundColor Green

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

        # Accept the legacy two-executable package or the exact pinned NEW_1
        # native-Q4 package, which also includes the Qwen35 CPU license file.
        $expectedFiles = @("inference_daemon.exe", "inference_server.exe")
        $nativeQ4Entries = @(
            $manifest.optional_cpu_engines |
                Where-Object { $_.name -eq "qwen35-native-q4" }
        )
        if ($nativeQ4Entries.Count -gt 0) {
            if ($nativeQ4Entries.Count -ne 1) { return $false }
            $nativeQ4 = $nativeQ4Entries[0]
            if ($nativeQ4.built -ne $true) { return $false }
            if ($nativeQ4.source_revision -ne "940cb16c11ac15ccf7eda855ae82a24d7cdacf67") { return $false }
            if ($nativeQ4.model_repository -ne "danmoreng/Qwen3.5-0.8B-H128-Q4-G32-DOT4") { return $false }
            if ($nativeQ4.model_revision -ne "cf942cf357deac8ae012b5936edf9c25e007c0ee") { return $false }
            if ($nativeQ4.model_sha256 -ne "6553a4855f7344070e2a835cd30ff04212304e081c89658fe71b78e77164955a") { return $false }
            if ($nativeQ4.activation -ne "explicit --native-q4-model-dir and --native-q4-weights") { return $false }
            if ($manifest.cpu_engine -ne "llama.cpp") { return $false }
            if ($manifest.cpu_engine_revision -ne "d0a75b311e636c2aee571ba7ef0b555a60370523") { return $false }
            $expectedFiles += "licenses/qwen35-cpu-MIT.txt"
        }

        $actualFiles = @($manifest.files.PSObject.Properties.Name | Sort-Object)
        $expectedFiles = @($expectedFiles | Sort-Object)
        if (($actualFiles -join "|") -ne ($expectedFiles -join "|")) { return $false }

        # Hash and size-check every asset, including the required Q4 license.
        foreach ($name in $expectedFiles) {
            $relativePath = $name.Replace("/", "\")
            $binary = Join-Path $PackageDirectory ("bin\" + $relativePath)
            if (-not (Test-Path -LiteralPath $binary -PathType Leaf)) { return $false }
            $entryProperty = $manifest.files.PSObject.Properties[$name]
            if (-not $entryProperty) { return $false }
            $entry = $entryProperty.Value
            if ($entry.size -le 0) { return $false }
            if ($entry.sha256 -notmatch "^[0-9a-f]{64}$") { return $false }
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
$hasCustomEngineSelector = [bool](Select-String -LiteralPath $appSourcePath -SimpleMatch "Use Custom Inference Engine" -Quiet)
$hasGpuHardwarePanel = [bool](Select-String -LiteralPath $appSourcePath -SimpleMatch "GPU hardware and settings" -Quiet)
if (-not ($hasAdvancedToggle -and $hasCustomEngineSelector -and $hasGpuHardwarePanel)) {
    throw "This Workspace source is missing the Advanced custom inference section. Use the current main branch source."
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
    Write-Host "Building the llama.cpp-based Workspace only. No custom engine source folder or separate model file is required." -ForegroundColor Green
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
Write-Host "Step 2/4: Run the complete Workspace backend test suite." -ForegroundColor Yellow
Invoke-Checked $VenvPython @("-m", "unittest", "discover", "-s", (Join-Path $BackendDirectory "tests"), "-v") $AppRoot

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
Invoke-Checked "npm" @("run", "desktop:build") $FrontendDirectory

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
4. To use NEW_1, open Settings > Advanced and import:
   $EnginePackageDirectory
5. Select Use NEW_1 native Q4 (CPU) and load the same Qwen3.5 GGUF model.
   Its pinned calibrated CPU weights are downloaded and verified on first load.
6. Switch to Use llama.cpp (CPU default) to compare performance on the same machine.

Selected Qwen3.5 GGUF model:
$ModelPath

Runtime ZIP:
$EngineZip

The optional engine package and real-model generation were tested. The complete Workspace backend test suite also passed. Model weights are not bundled.
"@
}
else {
    $Instructions = @"
Local AI Workspace (llama.cpp build)

1. Install Local-AI-Workspace-Setup.exe.
2. Open Local AI Workspace and go to Settings.
3. The llama.cpp CPU runtime is included with the installer and is ready to use.
4. Open Settings > Models, select a GGUF model, and choose Load.
5. Start chatting. The Custom Inference Engine is optional and is not required by this build.

The complete Workspace backend test suite runs before the Windows installer is created. The build downloads and SHA-256 verifies the pinned llama.cpp CPU release before bundling it. Model weights are not bundled; import your own GGUF files.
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
    Write-Host "  Inference provider: llama.cpp (default; custom engine omitted)"
}
Write-Host "  Instructions:        $(Join-Path $OutputDirectory 'HOW-TO-USE.txt')"

try { Stop-Transcript | Out-Null } catch { }
