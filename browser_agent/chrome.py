from __future__ import annotations

import json
import socket
import subprocess
import time
from pathlib import Path
from typing import Optional
from urllib.request import urlopen

import psutil
from loguru import logger


class ChromeProcessManager:
    def __init__(
        self,
        executable_path: str,
        user_data_dir: str,
        profile_name: str = "Default",
        port: int = 9222,
        startup_timeout: float = 15.0,
        downloads_dir: Optional[str | Path] = None,
    ):
        self.executable_path = executable_path
        self.user_data_dir = Path(user_data_dir)
        self.profile_name = profile_name
        self.port = port
        self.startup_timeout = startup_timeout
        self.downloads_dir = Path(downloads_dir) if downloads_dir else None
        self._process: Optional[subprocess.Popen] = None
        self._started_by_manager = False

    def ensure_download_preferences(self) -> None:
        if not self.downloads_dir:
            return
        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        prefs_path = self.user_data_dir / self.profile_name / "Preferences"
        prefs_path.parent.mkdir(parents=True, exist_ok=True)
        prefs: dict = {}
        if prefs_path.is_file():
            try:
                loaded = json.loads(prefs_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    prefs = loaded
            except (OSError, json.JSONDecodeError):
                return

        target = str(self.downloads_dir)
        download_cfg = prefs.get("download")
        if not isinstance(download_cfg, dict):
            download_cfg = {}
        savefile_cfg = prefs.get("savefile")
        if not isinstance(savefile_cfg, dict):
            savefile_cfg = {}

        if (
            download_cfg.get("default_directory") == target
            and download_cfg.get("prompt_for_download") is False
            and savefile_cfg.get("default_directory") == target
        ):
            return

        download_cfg["default_directory"] = target
        download_cfg["prompt_for_download"] = False
        savefile_cfg["default_directory"] = target
        prefs["download"] = download_cfg
        prefs["savefile"] = savefile_cfg
        prefs_path.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start_or_connect(self) -> str:
        self.user_data_dir.mkdir(parents=True, exist_ok=True)

        existing_port = self._existing_profile_port()
        if existing_port is not None:
            self.port = existing_port
            logger.info(f"Reusing Atlas Chrome on CDP port {self.port}")
            return self.endpoint

        if not Path(self.executable_path).is_file():
            raise FileNotFoundError(
                f"Chrome executable does not exist: {self.executable_path}"
            )

        self.ensure_download_preferences()
        self.port = self._find_available_port()
        command = [
            self.executable_path,
            f"--user-data-dir={self.user_data_dir}",
            f"--profile-directory={self.profile_name}",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={self.port}",
            "--no-first-run",
            "--no-default-browser-check",
        ]

        logger.info(
            f"Starting Atlas Chrome with profile {self.user_data_dir} on port {self.port}"
        )
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        self._started_by_manager = True

        if not self._wait_for_endpoint():
            self.shutdown()
            raise RuntimeError(
                f"Atlas Chrome did not expose CDP at {self.endpoint} "
                f"within {self.startup_timeout:g} seconds."
            )

        return self.endpoint

    def disconnect(self) -> None:
        self._process = None
        self._started_by_manager = False

    def shutdown(self) -> None:
        if not self._started_by_manager or not self._process:
            return

        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()

        self.disconnect()

    def _existing_profile_port(self) -> Optional[int]:
        active_port_file = self.user_data_dir / "DevToolsActivePort"
        ports = []
        if active_port_file.is_file():
            try:
                ports.append(int(active_port_file.read_text(encoding="utf-8").splitlines()[0]))
            except (OSError, ValueError, IndexError):
                pass

        profile_text = str(self.user_data_dir).lower()
        for process in psutil.process_iter(["name", "cmdline"]):
            try:
                if (process.info.get("name") or "").lower() != "chrome.exe":
                    continue
                command_line = " ".join(process.info.get("cmdline") or [])
                if profile_text not in command_line.lower():
                    continue
                for argument in command_line.split():
                    if argument.startswith("--remote-debugging-port="):
                        ports.append(int(argument.split("=", 1)[1]))
            except (OSError, ValueError, psutil.Error):
                continue

        for port in dict.fromkeys(ports):
            if self._cdp_ready(port):
                return port
        return None

    def _find_available_port(self) -> int:
        for port in range(self.port, self.port + 20):
            if not self._port_in_use(port):
                return port
        raise RuntimeError("No available local CDP port found for Atlas Chrome.")

    @staticmethod
    def _port_in_use(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            return sock.connect_ex(("127.0.0.1", port)) == 0

    @staticmethod
    def _cdp_ready(port: int) -> bool:
        try:
            with urlopen(f"http://127.0.0.1:{port}/json/version", timeout=0.5) as response:
                return response.status == 200
        except OSError:
            return False

    def _wait_for_endpoint(self) -> bool:
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self._cdp_ready(self.port):
                return True
            if self._process and self._process.poll() is not None:
                return False
            time.sleep(0.25)
        return False
