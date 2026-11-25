@echo off
chcp 65001 >nul
title Launcher PDF Suite Pro v5.0
cd /d "%~dp0"

set "EXPECTED_VER=5.0"
set "TARGET_URL=http://127.0.0.1:5001/"
set "FORCE_BROWSER=0"

if /i "%~1"=="--browser" (
    set "FORCE_BROWSER=1"
) else if not "%~1"=="" (
    echo "%~1" | findstr /b /i "\"tools/" >nul
    if not errorlevel 1 set "TARGET_URL=http://127.0.0.1:5001/%~1"
)

echo ========================================================
echo         INICIANDO PDF SUITE PRO (MODULAR %EXPECTED_VER%)
echo ========================================================

rem 1. Verificar se o servidor ja esta ativo na porta 5001 E ja esta na versao 5.0
powershell -NoProfile -Command "try { $r = Invoke-RestMethod -Uri 'http://127.0.0.1:5001/status' -TimeoutSec 1; if ($r.version -eq '%EXPECTED_VER%' -and $r.routes_v5 -eq $true) { exit 0 } else { exit 2 } } catch { exit 1 }"
if %errorlevel% equ 0 (
    echo [OK] Servidor local v%EXPECTED_VER% ja esta rodando e atualizado!
    goto :OPEN_APP
)

if %errorlevel% equ 2 (
    echo [INFO] Versao antiga do servidor detectada na porta 5001. Atualizando para v%EXPECTED_VER%...
    powershell -NoProfile -Command "$conns = Get-NetTCPConnection -LocalPort 5001 -State Listen -ErrorAction SilentlyContinue; foreach ($c in $conns) { Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue }"
    timeout /t 1 /nobreak >nul
)

rem 2. Localizar o executavel real do Python (.venv, PATH, py launcher, Scoop ou AppData)
set "PY_EXE="
set "PY_ARGS="
if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY_EXE=%~dp0.venv\Scripts\python.exe"
)
if not defined PY_EXE (
    python -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PY_EXE=python"
)
if not defined PY_EXE (
    py -3 -c "import sys" >nul 2>&1
    if not errorlevel 1 (
        set "PY_EXE=py"
        set "PY_ARGS=-3"
    )
)
if not defined PY_EXE (
    if exist "%USERPROFILE%\scoop\apps\python\current\python.exe" (
        set "PY_EXE=%USERPROFILE%\scoop\apps\python\current\python.exe"
    )
)
if not defined PY_EXE (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
        if exist "%%~fD\python.exe" set "PY_EXE=%%~fD\python.exe"
    )
)

if not defined PY_EXE (
    echo [AVISO] Python nao encontrado no sistema. Abrindo PDF Suite Pro em Modo Navegador 100%% Offline...
    start "" "%~dp0index.html"
    timeout /t 2 /nobreak >nul
    exit /b 0
)

rem 3. Instalar dependencias somente se algum modulo essencial estiver ausente
echo [1/3] Verificando modulos Python locais...
"%PY_EXE%" %PY_ARGS% -c "import flask, flask_cors, fitz, PIL, xhtml2pdf, pdf2docx, openpyxl" >nul 2>&1
if errorlevel 1 (
    echo [INFO] Instalando dependencias ausentes do requirements.txt...
    "%PY_EXE%" %PY_ARGS% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [AVISO] Algumas dependencias nao puderam ser instaladas. Verifique o Python/pip.
    )
)

rem 4. Iniciar Servidor Local em segundo plano
echo [2/3] Iniciando Servidor Local v%EXPECTED_VER% (http://127.0.0.1:5001)...
start "PDF Suite Pro Server" /min "%PY_EXE%" %PY_ARGS% pdf_server.py

rem 5. Aguardar servidor responder (ate 6s) e abrir em Modo App Desktop
echo [3/3] Aguardando servidor ficar pronto...
powershell -NoProfile -Command "for ($i=0; $i -lt 15; $i++) { try { $r = Invoke-RestMethod -Uri 'http://127.0.0.1:5001/status' -TimeoutSec 1; if ($r.status -eq 'online') { break } } catch { Start-Sleep -Milliseconds 400 } }"

:OPEN_APP
set "APP_BROWSER="
if "%FORCE_BROWSER%"=="0" (
    if exist "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" set "APP_BROWSER=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
    if not defined APP_BROWSER if exist "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe" set "APP_BROWSER=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"
    if not defined APP_BROWSER if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "APP_BROWSER=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
    if not defined APP_BROWSER if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "APP_BROWSER=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
    if not defined APP_BROWSER if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" set "APP_BROWSER=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
)

if defined APP_BROWSER (
    echo [OK] Abrindo em janela nativa App Desktop...
    start "" "%APP_BROWSER%" "--app=%TARGET_URL%" --window-size=1380,880
) else (
    start "" "%TARGET_URL%"
)

echo.
echo ========================================================
echo   PRONTO! SERVIDOR v%EXPECTED_VER% ATIVO EM %TARGET_URL%
echo ========================================================
timeout /t 1 /nobreak >nul
exit /b 0
