# SDForge (alpha)

A Krita plugin for 3D modeling of SDF scenes with raymarching rendering (ModernGL + PyQt5).

## Requirements

- Windows x64.
- Krita built on Qt5 with embedded Python 3.13 — Krita 5.3.x.
  Krita 6.x (Qt6) and Krita 5.2.x / Krita Plus (Python 3.10) are not supported.
- A GPU with OpenGL 3.3 Core support.

## Installation

1. In Krita, open the resource folder: **Settings → Manage Resources → Open Resource Folder**, then go to the `pykrita` subfolder (create it if missing). The default path is `%APPDATA%\krita\pykrita`.
2. Close Krita — a running Krita keeps the plugin's DLLs locked, so replacing an existing installation would fail.
3. Copy three items into `pykrita`:
   - the `SDForge_alpha` folder;
   - the `piplib` folder;
   - the `SDForge_alpha.desktop` file.

   The `piplib` folder is required and must sit next to `SDForge_alpha` — that is where the plugin looks for it.
4. Start Krita and enable the plugin: **Settings → Configure Krita → Python Plugin Manager → SDForge (alpha)**.
5. Restart Krita.
6. Open the plugin: **Tools → Scripts → SDForge**.

## First Launch & Performance

- **First launch:** On the very first startup, the plugin may freeze Krita for about **1.5 minutes** and peak at **8–10 GB of RAM** (while initializing/compiling shaders). Please wait for it to finish — all subsequent launches are fast.
- **Tested hardware:** Developed and tested on **AMD Radeon RX 6500 XT (4 GB VRAM)** and **32 GB RAM**.

## If the plugin does not show up, or your Krita version differs

Open **Tools → Scripts → Scripter**, paste and run:

```python
import sys, os
p = os.path.join(os.environ["APPDATA"], "krita", "pykrita")
if p not in sys.path:
    sys.path.insert(0, p)
import SDForge_alpha
```

The **SDForge** entry appears in **Tools → Scripts** immediately, no restart needed. This lasts for one session only: run the command again after restarting Krita.

To see what exactly does not match, run in Scripter:

```python
import platform
from krita import Krita
print("Krita:", Krita.instance().version())
print("Python:", platform.python_version())
import PyQt5.QtCore as qc
print("PyQt5:", qc.PYQT_VERSION_STR, "Qt:", qc.QT_VERSION_STR)
```

What the output means:

- **Python is not 3.13** — the bundled `piplib` libraries will not load. Use a Krita build with Python 3.13, or replace the contents of `piplib` with libraries built for your Python version; this cannot be fixed with a Scripter command.
- **`import PyQt5` fails** — this is a Qt6 build (Krita 6.x); the plugin is written for PyQt5.
- **`No module named 'moderngl'` / `mgl`** — the `piplib` folder was not copied, or it is not next to `SDForge_alpha`.

## Data

The project database and log are created in `pykrita\SDForge data\`. Deleting this folder resets all projects.

* **Optional support (Boosty):** [https://boosty.to/sdforge](https://boosty.to/sdforge) This is an early alpha, so bug reports, feedback, and feature ideas are super welcome! I'll be taking a short break for the New Year holidays and plan to resume development on the next update in January.

## License

SDForge is licensed under the [GNU General Public License v3.0](LICENSE).
Copyright (C) 2026 lomovoyPlayer