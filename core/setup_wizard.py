"""
setup_wizard.py
First-Boot Onboarding and PDK Environment Initializer for Silis ASIC EDA.
Provides a native Qt6 modal dialog with a progress bar and background thread
to provision ~/.silis, workspace ~/silis, and copy bundled PDK assets.
Also provides headless/CLI execution for non-interactive and test environments.
"""

import os
import sys
import shutil
import time
import stat
import subprocess
from pathlib import Path
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QApplication,
    QFrame,
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFont, QPalette, QFontDatabase


def _get_silis_home() -> str:
    env_home = os.environ.get("SILIS_HOME", "").strip()
    return os.path.abspath(os.path.expanduser(env_home)) if env_home else os.path.expanduser("~/.silis")


def _find_pdk_source_candidates(variant: str, source_pdk_dir=None) -> list:
    """Returns prioritized candidate directories for an SSA PDK variant."""
    appdir = os.environ.get("APPDIR", "")
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    ext_pdk = os.environ.get("SILIS_EXTERNAL_PDK_ROOT", "")
    env_pdk = os.environ.get("PDK_ROOT", "")
    raw = [
        os.path.join(source_pdk_dir, variant) if source_pdk_dir else None,
        os.path.join(appdir, "assets", "pdk", variant) if appdir else None,
        os.path.join(repo_root, "assets", "pdk", variant),
        os.path.join(ext_pdk, variant) if ext_pdk else None,
        os.path.join(env_pdk, variant) if env_pdk else None,
    ]
    return [c for c in raw if c and os.path.isdir(c) and any(os.scandir(c))]


def _has_installed_ssa_pdk(silis_home: str) -> bool:
    """Return True if at least one SSA PDK is installed and non-empty under <silis_home>/pdks."""
    pdks_dir = os.path.join(silis_home, "pdks")
    if not os.path.isdir(pdks_dir):
        return False
    try:
        from core.pdkmanagers.pdk.setup_agent import PDKSetupAgent
        agent = PDKSetupAgent(silis_home=silis_home)
        installed = agent.list_installed()
        if isinstance(installed, dict):
            for pid, info in installed.items():
                if isinstance(info, dict):
                    r = info.get("root") or ""
                    pdir = os.path.join(pdks_dir, pid)
                    if (r and os.path.isdir(r)) or (os.path.isdir(pdir) and any(os.scandir(pdir))):
                        return True
    except Exception:
        pass
    for entry in os.listdir(pdks_dir):
        if entry in ("pdk_master.json", "pdk_aliases.json"):
            continue
        pdir = os.path.join(pdks_dir, entry)
        if os.path.isdir(pdir) and any(os.scandir(pdir)):
            return True
    return False


def is_first_boot_needed() -> bool:
    """Check if the user environment has completed SSA-native first-boot provisioning."""
    silis_home = _get_silis_home()
    marker = os.path.join(silis_home, ".initialized")
    if not os.path.isfile(marker):
        return True
    if not _has_installed_ssa_pdk(silis_home):
        return True
    return False


class SetupWorker(QThread):
    """Background worker thread performing SSA-native directory creation and PDK provisioning."""

    progress_updated = pyqtSignal(int, str)
    finished_success = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, source_pdk_dir=None, selected_pdk: str = "sky130A", parent=None):
        super().__init__(parent)
        self.source_pdk_dir = source_pdk_dir
        self.selected_pdk = selected_pdk

    def run(self):
        try:
            self._do_setup()
            self.finished_success.emit()
        except Exception as e:
            self.failed.emit(str(e))

    def _do_setup(self):
        self.progress_updated.emit(5, "Creating user directory structures...")
        home_silis = os.path.expanduser("~/silis")
        dot_silis = _get_silis_home()

        subdirs = [
            os.path.join(home_silis, "projects"),
            os.path.join(home_silis, "templates"),
            os.path.join(dot_silis, "config"),
            os.path.join(dot_silis, "designs"),
            os.path.join(dot_silis, "macrocache"),
            os.path.join(dot_silis, "reports"),
            os.path.join(dot_silis, "ssa"),
            os.path.join(dot_silis, "pdks"),
        ]
        for d in subdirs:
            os.makedirs(d, exist_ok=True)
            time.sleep(0.01)

        appdir = os.environ.get("APPDIR", "")
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

        # Stage bundled SSA configs into <silis_home>/ssa
        self.progress_updated.emit(20, "Provisioning SSA family configuration profiles...")
        ssa_dst = os.path.join(dot_silis, "ssa")
        for s_cand in (
            os.path.join(appdir, "assets", "ssa") if appdir else None,
            os.path.join(repo_root, "assets", "ssa"),
        ):
            if s_cand and os.path.isdir(s_cand):
                try:
                    shutil.copytree(s_cand, ssa_dst, dirs_exist_ok=True)
                    break
                except Exception:
                    pass

        # Provision pdk_aliases.json
        for ac in (
            os.path.join(appdir, "assets", "ssa", "pdk_aliases.json") if appdir else None,
            os.path.join(repo_root, "assets", "ssa", "pdk_aliases.json"),
        ):
            if ac and os.path.isfile(ac):
                try:
                    shutil.copy2(ac, os.path.join(dot_silis, "ssa", "pdk_aliases.json"))
                    shutil.copy2(ac, os.path.join(dot_silis, "pdks", "pdk_aliases.json"))
                    break
                except Exception:
                    pass

        # Provision PDK via PDKSetupAgent (sync + local/online install)
        self.progress_updated.emit(40, "Synchronizing SSA PDK catalog...")
        from core.pdkmanagers.pdk.setup_agent import PDKSetupAgent
        agent = PDKSetupAgent(silis_home=dot_silis)
        try:
            agent.sync()
        except Exception as sync_err:
            self.progress_updated.emit(45, f"Catalog sync skipped (offline): {sync_err}")

        if not _has_installed_ssa_pdk(dot_silis):
            target_pdk = self.selected_pdk or "sky130A"
            bundled_root = os.path.join(appdir, "assets", "pdk") if appdir else ""
            variants = [target_pdk]
            if bundled_root and os.path.isdir(bundled_root):
                for d in sorted(os.listdir(bundled_root)):
                    if d not in variants and os.path.isdir(os.path.join(bundled_root, d)) and any(os.scandir(os.path.join(bundled_root, d))):
                        variants.append(d)
            for p_var in variants:
                local_cands = _find_pdk_source_candidates(p_var, source_pdk_dir=self.source_pdk_dir)
                if local_cands:
                    self.progress_updated.emit(60, f"Installing {p_var} from {local_cands[0]}...")
                    agent.install_from_path(p_var, local_cands[0], set_default=(p_var == target_pdk))
                elif p_var == target_pdk:
                    self.progress_updated.emit(60, f"Installing {p_var} via SSA setup agent...")
                    agent.install(p_var, set_default=True)
        else:
            self.progress_updated.emit(75, "Existing SSA PDK installation verified.")

        # 85%: Desktop integration & System Icons
        self.progress_updated.emit(85, "Installing desktop menu shortcuts and application icons...")
        apps_dir = os.path.expanduser("~/.local/share/applications")
        icons_dir = os.path.expanduser("~/.local/share/icons/hicolor/256x256/apps")
        pixmaps_dir = os.path.expanduser("~/.local/share/pixmaps")
        os.makedirs(apps_dir, exist_ok=True)
        os.makedirs(icons_dir, exist_ok=True)
        os.makedirs(pixmaps_dir, exist_ok=True)

        icon_src = (
            os.path.join(appdir, "silisicon.png") if appdir and os.path.isfile(os.path.join(appdir, "silisicon.png"))
            else os.path.join(repo_root, "packaging", "silisicon.png") if os.path.isfile(os.path.join(repo_root, "packaging", "silisicon.png"))
            else os.path.join(repo_root, "silisicon.png")
        )
        if os.path.isfile(icon_src):
            try:
                shutil.copy2(icon_src, os.path.join(icons_dir, "silisicon.png"))
                shutil.copy2(icon_src, os.path.join(pixmaps_dir, "silisicon.png"))
            except Exception:
                pass

        appimage_bin = os.environ.get("APPIMAGE") or os.path.expanduser("~/.local/bin/silis")
        desktop_content = f"""[Desktop Entry]
Type=Application
Name=Silis ASIC EDA Studio
GenericName=ASIC Physical Design Studio
Comment=Real-Time ASIC Physical Design, Floorplanning, and Signoff Studio
Exec={appimage_bin} %F
Icon=silisicon
Terminal=false
Categories=Development;Engineering;Electronics;
Keywords=ASIC;EDA;VLSI;Floorplan;OpenROAD;Yosys;Verilog;Silicon;
MimeType=application/x-silis-project;application/x-silisproj;
StartupWMClass=silis
"""
        desktop_file = os.path.join(apps_dir, "silis.desktop")
        try:
            with open(desktop_file, "w") as f:
                f.write(desktop_content)
            try:
                subprocess.run(["update-desktop-database", apps_dir], capture_output=True, timeout=2)
            except Exception:
                pass
        except Exception as e:
            print(f"[First-Boot Setup WARN] Could not write desktop entry: {e}")

        # 90%: Host CLI executable in ~/.local/bin/silis
        self.progress_updated.emit(90, "Registering host CLI executable in ~/.local/bin/silis...")
        local_bin = os.path.expanduser("~/.local/bin")
        os.makedirs(local_bin, exist_ok=True)
        cli_symlink = os.path.join(local_bin, "silis")
        try:
            if os.path.lexists(cli_symlink):
                try:
                    os.remove(cli_symlink)
                except Exception:
                    pass
            if os.environ.get("APPIMAGE"):
                os.symlink(os.environ["APPIMAGE"], cli_symlink)
            elif appdir and os.path.isfile(os.path.join(appdir, "AppRun")):
                launcher_script = f"#!/bin/bash\nexec \"{os.path.join(appdir, 'AppRun')}\" \"$@\"\n"
                with open(cli_symlink, "w") as f:
                    f.write(launcher_script)
                st = os.stat(cli_symlink)
                os.chmod(cli_symlink, st.st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
            else:
                launcher_script = f"#!/bin/bash\nexec python3 \"{os.path.join(repo_root, 'silis.py')}\" \"$@\"\n"
                with open(cli_symlink, "w") as f:
                    f.write(launcher_script)
                st = os.stat(cli_symlink)
                os.chmod(cli_symlink, st.st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        except Exception as e:
            print(f"[First-Boot Setup WARN] Could not register CLI symlink: {e}")

        # 94%: Register Python SDK host bridge
        self.progress_updated.emit(94, "Registering Python SDK host bridge...")
        try:
            from core.sdk_installer import install_host_sdk_bridge
            install_host_sdk_bridge(appimage_path=os.environ.get("APPIMAGE"))
        except Exception as e:
            print(f"[First-Boot Setup WARN] Could not install SDK host bridge: {e}")

        # 97%: Stage starter project and templates
        self.progress_updated.emit(97, "Staging starter project and templates...")
        demo_dest = os.path.join(home_silis, "projects", "demo_chip_top")
        if not os.path.exists(demo_dest):
            demo_src = os.path.join(repo_root, "examples", "cpp_macro_to_sv_chip", "chip_top_proj")
            if not os.path.isdir(demo_src) and appdir:
                demo_src = os.path.join(appdir, "examples", "cpp_macro_to_sv_chip", "chip_top_proj")
            if os.path.isdir(demo_src):
                try:
                    shutil.copytree(demo_src, demo_dest)
                except Exception:
                    pass

        # Mark initialization complete
        self.progress_updated.emit(99, "Writing initialization marker...")
        marker_file = os.path.join(dot_silis, ".initialized")
        with open(marker_file, "w") as f:
            f.write(f"SILIS_INITIALIZED=1\nTIMESTAMP={time.time()}\nVERSION=1.0.0\n")

        self.progress_updated.emit(100, "Setup complete.")


class FirstBootSetupDialog(QDialog):
    """
    Pure native Qt6 modal dialog showing setup progress.
    Conforms strictly to Silis EDA standards: no emojis, native system palette.
    """

    def __init__(self, source_pdk_dir=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Silis EDA First-Boot Environment Setup")
        self.setFixedSize(540, 240)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.CustomizeWindowHint | Qt.WindowType.WindowTitleHint)
        self.source_pdk_dir = source_pdk_dir
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        title_label = QLabel("Initializing Silis Physical Design Environment")
        title_font = QFont()
        title_font.setPointSize(11)
        title_font.setBold(True)
        title_label.setFont(title_font)
        layout.addWidget(title_label)

        desc_label = QLabel(
            "Setting up user workspace at ~/silis, provisioning application data at ~/.silis,\n"
            "and provisioning SSA semiconductor process design kit libraries."
        )
        desc_label.setWordWrap(True)
        layout.addWidget(desc_label)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel("Preparing environment...", self)
        font_mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        font_mono.setPointSize(8)
        self.status_label.setFont(font_mono)
        layout.addWidget(self.status_label)

        btn_box = QHBoxLayout()
        btn_box.addStretch(1)
        self.btn_finish = QPushButton("Launch Silis", self)
        self.btn_finish.setEnabled(False)
        self.btn_finish.clicked.connect(self.accept)
        btn_box.addWidget(self.btn_finish)
        layout.addLayout(btn_box)

    def start_setup(self):
        self.worker = SetupWorker(source_pdk_dir=self.source_pdk_dir, parent=self)
        self.worker.progress_updated.connect(self._on_progress)
        self.worker.finished_success.connect(self._on_finished)
        self.worker.failed.connect(self._on_failed)
        self.worker.start()

    def _on_progress(self, pct: int, msg: str):
        self.progress_bar.setValue(pct)
        self.status_label.setText(msg)

    def _on_finished(self):
        self.progress_bar.setValue(100)
        self.status_label.setText("Initialization finished successfully.")
        self.btn_finish.setEnabled(True)
        # Auto-accept after 1 second if modal
        self.accept()

    def _on_failed(self, error_msg: str):
        self.status_label.setText(f"Error during initialization: {error_msg}")
        self.btn_finish.setText("Close")
        self.btn_finish.setEnabled(True)


def run_headless_setup(source_pdk_dir=None) -> bool:
    """Synchronous headless runner for CLI / offscreen modes."""
    worker = SetupWorker(source_pdk_dir=source_pdk_dir)
    status_history = []
    worker.progress_updated.connect(lambda pct, msg: print(f"[First-Boot Setup {pct}%] {msg}"))
    try:
        worker._do_setup()
        return True
    except Exception as e:
        print(f"[First-Boot Setup ERROR] {e}", file=sys.stderr)
        return False


def run_first_boot_if_needed(app=None, source_pdk_dir=None) -> bool:
    """
    Main entry point invoked by silis.py or AppRun.
    Checks if first boot is needed, launches dialog or headless runner.
    """
    if not is_first_boot_needed():
        return True

    is_headless = (
        os.environ.get("SILIS_HEADLESS_TEST") == "1"
        or os.environ.get("QT_QPA_PLATFORM") == "offscreen"
        or not os.environ.get("DISPLAY")
    )

    if is_headless or app is None:
        print("[Silis Initializer] Performing first-boot initialization in headless mode...")
        return run_headless_setup(source_pdk_dir=source_pdk_dir)
    else:
        dialog = FirstBootSetupDialog(source_pdk_dir=source_pdk_dir)
        dialog.start_setup()
        result = dialog.exec()
        return result == QDialog.DialogCode.Accepted
