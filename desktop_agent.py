import subprocess

class DesktopAgent:
    def __init__(self):
        pass
    
    def execute_task(self, prompt: str) -> str:
        """Execute a terminal command and return the output."""
        try:
            result = subprocess.run(
                prompt,
                shell=True,
                capture_output=True,
                text=True,
                timeout=60
            )
            output = result.stdout
            if result.stderr:
                output += result.stderr
            if result.returncode != 0:
                output += f"\nExit code: {result.returncode}"
            return output if output.strip() else "(no output)"
        except subprocess.TimeoutExpired:
            return "Error: Command timed out"
        except Exception as e:
            return f"Error: {str(e)}"


if __name__ == "__main__":
    # Simple test
    agent = DesktopAgent()
    print(agent.execute_task("echo Hello from DesktopAgent"))
