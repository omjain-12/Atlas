from desktop_agent import DesktopAgent

class Frontend:
    def __init__(self):
        self.agent = DesktopAgent()
    
    def run(self):
        print("DesktopAgent Frontend - Type a command and press Enter (or 'exit' to quit)")
        while True:
            try:
                prompt = input("> ")
                if prompt.lower() == 'exit':
                    break
                output = self.agent.execute_task(prompt)
                print(output)
            except KeyboardInterrupt:
                break
        print("Goodbye!")

if __name__ == "__main__":
    frontend = Frontend()
    frontend.run()