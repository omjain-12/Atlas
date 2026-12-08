import subprocess
import psutil
from typing import List, Dict


class SystemTools:
    # These must pass through a security/policy layer before execution
    def run_powershell(self, command: str) -> str:
        try:
            result = subprocess.run(
                ["powershell.exe", "-Command", command],
                capture_output=True,
                text=True,
                check=True,
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError as e:
            return f"Error: {e.stderr.strip()}"
        except Exception as e:
            return f"Error: {str(e)}"

    def read_file(self, path: str, offset: int = 0, limit: int = -1) -> str:
        """Read UTF-8 text from a zero-based character offset. Limit -1 reads to EOF."""
        try:
            if offset < 0 or limit < -1:
                raise ValueError("Invalid offset or limit")
            with open(path, "r", encoding="utf-8") as f:
                if offset:
                    f.read(offset)
                return f.read(limit)
        except Exception as e:
            return f"Error reading file: {str(e)}"

    def write_file(self, path: str, content: str) -> bool:
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            return True
        except Exception as e:
            print(f"Error writing file: {str(e)}")
            return False

    def list_processes(self, name: str = "") -> List[Dict]:
        """Filter by case-insensitive process name substring, e.g. Code.exe."""
        processes = []
        for proc in psutil.process_iter(["pid", "name", "username"]):
            try:
                if name.casefold() in (proc.info["name"] or "").casefold():
                    processes.append(proc.info)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
        return processes
