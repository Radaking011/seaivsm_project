# SE-AI-VSM — Starter Project

First milestone: create a reproducible synthetic manufacturing event log, validate it,
and calculate baseline VSM metrics. The first domain example is CNC / precision-tool
manufacturing.

## Requirements
- Python 3.10 or newer (Python 3.11 recommended)
- Windows, macOS or Linux for portable authentication
- 16 GB RAM is sufficient; no GPU is required for this milestone.

## Installation

In a Python 3.11 virtual environment run `python -m pip install -r requirements.txt` for portable use.
On minimal Debian Linux images, install the OpenCV runtime libraries with
`apt-get update && apt-get install -y libgl1 libglib2.0-0 libxcb1` before launching the dashboard.

Managed Windows installations require `python -m pip install -r requirements-windows.txt`.

### Portable dashboard on Windows, macOS and Linux

From the project directory with the virtual environment active, run setup once in an interactive terminal.
Choose an administrator username and enter the same password twice (at least 12 characters).
Then use the run command on each launch.

```sh
python portable.py setup
python portable.py run
```

Open the local address printed by Streamlit. The dashboard listens on 127.0.0.1.
Use a trusted, private OS account. Anyone controlling that account controls the offline store.
Portable accounts are separate from Windows service accounts. Keep managed installations on the service.
Run in a shell without managed authentication settings or custom authentication paths.

#### Recovery and rollback

The private store is in `SE-AI-VSM/portable` under Windows LocalAppData or
`$XDG_DATA_HOME` (default `~/.local/share`) on macOS and Linux.
If login stops working, check the OS account, data location and private permissions.
Stop the dashboard before backing up or restoring the entire portable directory including SQLite sidecars.
Never replace an existing store with a fresh setup. If first setup was interrupted before any account
existed, preserve the incomplete directory by renaming it and repeat setup.
For rollback, stop the launcher, retain a private backup and restore the previous release and launch
configuration. Managed service accounts remain separate.

### Managed Windows setup (PowerShell)
```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements-windows.txt
```

## Running the Application

### 1. Interactive Web Dashboard (Streamlit)
For portable use follow the commands above. For a configured Windows authentication service use:
```powershell
streamlit run app.py
```
Or via virtual environment directly:
```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py
```

### 2. Command-Line Ingestion Pipeline
Ingest and analyze a manufacturing process file (.csv or .xlsx):
```powershell
python -m src.main --file data/raw/sample_cnc_production.csv
```
Or run the baseline synthetic generator:
```powershell
python -m src.main
```

### 3. Running Regression Tests
```powershell
python -m pytest tests/ -v
```

If `py -3.11` is unavailable, install Python 3.11 and reopen PowerShell.

## What this version does
1. Generates synthetic production-order event data.
2. Saves it to `data/raw/synthetic_cnc_events.csv`.
3. Checks required columns, timestamps, durations, and missing values.
4. Calculates order lead time and activity cycle-time summaries.
5. Saves reports under `outputs/`.

## Important research note
This is a **synthetic prototype dataset**, not real factory evidence. We will label it
as synthetic in experiments and later compare the pipeline against real, anonymized
manufacturing records if access becomes available. No ML accuracy claim is made at
this stage.

## Next milestone
Review the event schema with the project mentor, then add a persistent database layer
and process-mining discovery / conformance analysis.
