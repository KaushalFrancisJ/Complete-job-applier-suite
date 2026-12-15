---
name: job-suite
description: Start and manage the Complete Job Applier Suite watcher daemon, unified dashboard (localhost:8090), single sweeps, and tailored 1-page LaTeX resume generation.
---

# Complete Job Applier Suite

Use this skill when the user asks to start the job watcher, launch the dashboard, run a job sweep, or tailor a LaTeX resume for a specific role.

## Commands

Run from `C:\Personal\Project\Complete-job-applier-suite` using `.venv\Scripts\python.exe`:

1. **Start Unified Dashboard (`http://127.0.0.1:8090`)** (run as daemon):
   ```powershell
   .venv\Scripts\python.exe run.py --dashboard
   ```

2. **Start Continuous Job Watcher Daemon** (enforces `active_hours` in `config.json`, `07:00`–`19:00` IST):
   ```powershell
   .venv\Scripts\python.exe run.py --watch
   ```

3. **Run Single Sweep** (live or dry-run):
   ```powershell
   .venv\Scripts\python.exe run.py --once
   .venv\Scripts\python.exe run.py --once --dry-run --max-jobs 5
   ```

4. **Recompile Base 1-Page LaTeX Resume**:
   ```powershell
   $env:PATH = ($env:PATH -split ';' | Where-Object { $_ -notmatch 'agy\.exe' }) -join ';'
   & "$env:LOCALAPPDATA\Programs\MiKTeX\miktex\bin\x64\pdflatex.exe" -interaction=nonstopmode -output-directory=templates templates\resume_base.tex
   ```
