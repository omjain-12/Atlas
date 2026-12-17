import sys
from desktop_agent import DesktopAgent


def main():
    print("Desktop Agent Frontend")
    print("Type your prompt and press Enter to execute.")
    print("Type 'exit' to quit.")
    print("-" * 50)
    
    while True:
        try:
            prompt = input("\nPrompt> ").strip()
            
            if not prompt:
                continue
            
            if prompt.lower() == 'exit':
                print("Goodbye!")
                break
            
            print("\nExecuting task...")
            print("-" * 50)
            
            result = DesktopAgent.execute_task(prompt)
            
            print(f"Status: {result.status.value}")
            print(f"Summary: {result.summary}")
            if result.answer:
                print(f"Answer: {result.answer}")
            if result.errors:
                print(f"Errors: {result.errors}")
            print("-" * 50)
            
        except KeyboardInterrupt:
            print("\nGoodbye!")
            break
        except Exception as e:
            print(f"Error: {e}")


if __name__ == "__main__":
    main()
