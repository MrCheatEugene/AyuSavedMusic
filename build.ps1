param(
    [string]$AyuRoot = 'M:\ayu',
    [string]$VisualStudio = 'L:\VS'
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
Set-Location $PSScriptRoot

# Import the x64 MSVC environment. This only invokes the compiler toolchain.
$vcvars = Join-Path $VisualStudio 'VC\Auxiliary\Build\vcvars64.bat'
$environment = & $env:ComSpec /d /s /c ('""{0}" >nul && set"' -f $vcvars)
if ($LASTEXITCODE) { throw 'MSVC environment setup failed.' }
foreach ($line in $environment) {
    if ($line -match '^([^=]+)=(.*)$') {
        [Environment]::SetEnvironmentVariable($matches[1], $matches[2], 'Process')
    }
}

$td = Join-Path $AyuRoot 'tdesktop'
$qt = Join-Path $AyuRoot 'Libraries\win64\Qt-6.11.1'
$out = Join-Path $PSScriptRoot 'build'
$overlay = Join-Path $out 'headers'
New-Item -ItemType Directory -Force $out, "$overlay\main", "$overlay\mtproto", "$overlay\data", "$overlay\settings" | Out-Null

# The host headers use dllexport. Plugins consume those symbols as dllimport.
# Change copies only; the AyuGram checkout is never written to or rebuilt.
$session = [IO.File]::ReadAllText("$td\Telegram\SourceFiles\main\main_session.h")
$session = $session.Replace('__declspec(dllexport)', '__declspec(dllimport)')
[IO.File]::WriteAllText("$overlay\main\main_session.h", $session)
$mtp = [IO.File]::ReadAllText("$td\Telegram\SourceFiles\mtproto\mtp_instance.h")
$mtp = $mtp.Replace('__declspec(dllexport)', '__declspec(dllimport)')
$mtp = [regex]::Replace($mtp, '(template <typename Request>\s*)__declspec\(dllimport\)', '$1')
[IO.File]::WriteAllText("$overlay\mtproto\mtp_instance.h", $mtp)
# Inline ID helpers and templates need no DLL annotation in the consumer.
$ids = [IO.File]::ReadAllText("$td\Telegram\SourceFiles\data\data_peer_id.h")
$ids = $ids.Replace('__declspec(dllexport)', '')
[IO.File]::WriteAllText("$overlay\data\data_peer_id.h", $ids)

$builder = [IO.File]::ReadAllText("$td\Telegram\SourceFiles\settings\settings_builder.h")
[IO.File]::WriteAllText("$overlay\settings\settings_builder.h", $builder.Replace('__declspec(dllexport)', '__declspec(dllimport)'))

$includes = @(
    "$PSScriptRoot\include", $overlay,
    "$td\Telegram\SourceFiles", "$td\out\Telegram\gen",
    "$td\Telegram\lib_base", "$td\Telegram\lib_rpl",
    "$td\Telegram\lib_crl", "$td\Telegram\lib_tl", "$td\Telegram\lib_ui",
    "$td\Telegram\ThirdParty\GSL\include",
    "$td\Telegram\ThirdParty\range-v3\include",
    "$qt\include", "$qt\include\QtCore", "$qt\include\QtGui", "$qt\include\QtWidgets", "$qt\mkspecs\win32-msvc"
)
$compile = @(
    '/nologo', '/std:c++20', '/permissive-', '/Zc:__cplusplus', '/utf-8',
    '/EHsc', '/MT', '/O1', '/Gy', '/Gw', '/bigobj', '/W3', '/wd4848', '/Zi',
    '/DNDEBUG', '/DWIN32', '/D_WINDOWS', '/DWIN32_LEAN_AND_MEAN', '/DNOMINMAX',
    '/DUNICODE', '/D_UNICODE', '/DQT_STATIC', '/DQT_NO_KEYWORDS',
    '/DQT_NO_CAST_FROM_BYTEARRAY', '/DCRL_USE_WINAPI', '/D_CRT_SECURE_NO_WARNINGS'
) + ($includes | ForEach-Object { '/I"' + $_ + '"' }) + @(
    '/c', '"src\plugin.cpp"', '/Fo"build\plugin.obj"', '/Fd"build\compile.pdb"'
)
[IO.File]::WriteAllLines("$out\compile.rsp", $compile)
& cl.exe '@build\compile.rsp'
if ($LASTEXITCODE) { throw 'Compilation failed.' }

$link = @(
    '/NOLOGO', '/DLL', '/MACHINE:X64', '/INCREMENTAL:NO', '/OPT:REF', '/OPT:ICF',
    '/DEBUG', '/OUT:"build\AyuSavedMusic.dll"', '/PDB:"build\AyuSavedMusic.pdb"',
    '"build\plugin.obj"',
    ('"{0}\out\Telegram\MinSizeRel\AyuGram.lib"' -f $td),
    ('"{0}\out\Telegram\td_scheme.dir\MinSizeRel\td_scheme.lib"' -f $td),
    ('"{0}\out\Telegram\td_mtproto.dir\MinSizeRel\td_mtproto.lib"' -f $td),
    ('"{0}\out\Telegram\lib_base\MinSizeRel\lib_base.lib"' -f $td),
    ('"{0}\out\Telegram\lib_crl\lib_crl.dir\MinSizeRel\lib_crl.lib"' -f $td),
    ('"{0}\lib\Qt6Gui.lib"' -f $qt),
    ('"{0}\lib\Qt6Core.lib"' -f $qt),
    ('"{0}\lib\Qt6BundledPcre2.lib"' -f $qt),
    ('"{0}\Libraries\win64\openssl3\out\libcrypto.lib"' -f $AyuRoot),
    ('"{0}\Libraries\win64\zlib\Release\libzs.lib"' -f $AyuRoot),
    'kernel32.lib', 'user32.lib', 'advapi32.lib', 'shell32.lib', 'ole32.lib',
    'oleaut32.lib', 'comdlg32.lib', 'propsys.lib', 'uuid.lib', 'ws2_32.lib', 'bcrypt.lib', 'ntdll.lib',
    'version.lib', 'winmm.lib', 'netapi32.lib', 'userenv.lib', 'synchronization.lib',
    ('"{0}\lib\Qt6BundledHarfbuzz.lib"' -f $qt),
    ('"{0}\lib\Qt6BundledLibpng.lib"' -f $qt),
    ('"{0}\lib\Qt6BundledFreetype.lib"' -f $qt),
    ('"{0}\Libraries\win64\liblcms2\out\Release\src\liblcms2.a"' -f $AyuRoot),
    'authz.lib', 'crypt32.lib', 'icuuc.lib', 'icuin.lib',
    'gdi32.lib', 'imm32.lib', 'winspool.lib', 'shlwapi.lib', 'gdiplus.lib',
    'dwmapi.lib', 'uxtheme.lib', 'dwrite.lib', 'dxguid.lib', 'd3d12.lib',
    'dxgi.lib', 'd3d9.lib', 'd3d11.lib', 'shcore.lib', 'setupapi.lib',
    'mscms.lib', 'opengl32.lib', 'comctl32.lib'
)
[IO.File]::WriteAllLines("$out\link.rsp", $link)
& link.exe '@build\link.rsp'
if ($LASTEXITCODE) { throw 'Link failed.' }
& dumpbin.exe /HEADERS /EXPORTS /DEPENDENTS "$out\AyuSavedMusic.dll" |
    Set-Content "$out\binary-inspection.txt"
Write-Host "Built $out\AyuSavedMusic.dll (not loaded or executed)."
