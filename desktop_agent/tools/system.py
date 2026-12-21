import os
from pathlib import Path
import subprocess
import psutil
import re
from typing import List, Dict

from ..models import ErrorType, ExecutionError, ToolResult, ToolStatus


def is_read_only_powershell(command: str) -> bool:
    if re.search(
        r"\b(?:Set|New|Remove|Add|Clear|Move|Copy|Rename|Start|Stop|Restart|Invoke|Enable|Disable|Register|Unregister)-\w+"
        r"|\b(?:Out-File|Set-Content|Add-Content|Clear-Content|Export-Csv)\b"
        r"|SystemParametersInfo|RUNDLL32|\bAdd-Type\b",
        command,
        re.IGNORECASE,
    ):
        return False
    return bool(
        re.search(
            r"\b(?:Get|Test|Select|Where|Measure|Format|Compare|Resolve|Find|Group|Sort|ForEach)-\w+"
            r"|\[Environment\]::Get\w+|\$env:\w+",
            command,
            re.IGNORECASE,
        )
    )


class SystemTools:
    # These must pass through a security/policy layer before execution
    def run_powershell(self, command: str) -> ToolResult:
        """Run a PowerShell command and return stdout, stderr, exit code, and status."""
        try:
            result = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "$ErrorActionPreference = 'Stop'; " + command,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            output = result.stdout.strip()
            error_output = result.stderr.strip()
            if error_output:
                output = "\n".join(part for part in (output, error_output) if part)
            if result.returncode != 0:
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    output=output,
                    error=ExecutionError(
                        type=ErrorType.SYSTEM_ERROR,
                        message=error_output or output or f"PowerShell exited with code {result.returncode}.",
                    ),
                    execution_method="powershell",
                    metadata={"returncode": result.returncode, "stderr": error_output},
                )
            return ToolResult(
                success=True,
                status=ToolStatus.SUCCEEDED,
                output=output,
                execution_method="powershell",
                metadata={"returncode": result.returncode, "stderr": error_output},
            )
        except subprocess.TimeoutExpired as error:
            output = (error.stdout or error.stderr or "PowerShell command timed out.")
            return ToolResult(
                success=False,
                status=ToolStatus.TIMED_OUT,
                output=output,
                error=ExecutionError(
                    type=ErrorType.SYSTEM_ERROR,
                    message="PowerShell command timed out after 30 seconds.",
                ),
                execution_method="powershell",
            )
        except subprocess.CalledProcessError as e:
            message = e.stderr.strip() or str(e)
            return ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                output=e.stdout.strip() if e.stdout else None,
                error=ExecutionError(type=ErrorType.SYSTEM_ERROR, message=message),
                execution_method="powershell",
            )
        except Exception as e:
            return ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                error=ExecutionError(type=ErrorType.SYSTEM_ERROR, message=str(e)),
                execution_method="powershell",
            )

    @staticmethod
    def _resolve_user_path(path: str) -> str:
        """Expand Windows env vars (%VAR%, $env:VAR), $HOME, and ~ for file tools."""
        if not isinstance(path, str) or not path:
            return path
        resolved = path
        if "$HOME" in resolved:
            resolved = resolved.replace("$HOME", str(Path.home()))
        # Case-insensitive lookup for PowerShell-style $env:VAR or ${env:VAR}
        env_ci = {k.upper(): v for k, v in os.environ.items()}
        resolved = re.sub(
            r"\$\{?env:([A-Za-z_][A-Za-z0-9_]*)\}?",
            lambda m: env_ci.get(m.group(1).upper(), m.group(0)),
            resolved,
            flags=re.IGNORECASE,
        )
        resolved = os.path.expandvars(os.path.expanduser(resolved))
        return resolved

    def read_file(self, path: str, offset: int = 0, limit: int = -1) -> str:
        """Read UTF-8 text from a zero-based character offset. Limit -1 reads to EOF."""
        try:
            if offset < 0 or limit < -1:
                raise ValueError("Invalid offset or limit")
            resolved_path = self._resolve_user_path(path)
            with open(resolved_path, "r", encoding="utf-8") as f:
                if offset:
                    f.read(offset)
                return f.read(limit)
        except Exception as e:
            return f"Error reading file: {str(e)}"

    def write_file(self, path: str, content: str) -> bool:
        """Write UTF-8 text, creating the file or replacing all existing contents."""
        try:
            resolved_path = self._resolve_user_path(path)
            Path(resolved_path).parent.mkdir(parents=True, exist_ok=True)
            with open(resolved_path, "w", encoding="utf-8") as f:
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
