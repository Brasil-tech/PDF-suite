@echo off
title Launcher PDF Suite
echo ==================================================
echo      INICIANDO PDF SUITE & AGENTES
echo ==================================================

:: 1. Verificar e Instalar Dependências (apenas se necessario)
echo [1/3] Verificando ambiente Python...
pip install flask flask-cors pymupdf >nul 2>&1

:: 2. Iniciar Agente Servidor (Backend)
echo [2/3] Iniciando Servidor de Compressao (Agente 1)...
start "PDF Server Agent" /min python pdf_server.py

:: 3. Abrir Interface (Frontend)
echo [3/3] Abrindo Interface Principal...
start "" "http://localhost:5001"

echo.
echo ==================================================
echo   TUDO PRONTO! A JANELA DO SERVIDOR ESTA MINIMIZADA
echo ==================================================
timeout /t 3 >nul
exit
