import os
from dotenv import load_dotenv
from openai import OpenAI

# Load environment variables
load_dotenv()

api_key = os.environ.get("LLM_API_KEY")
base_url = os.environ.get("LLM_BASE_URL")
model = os.environ.get("LLM_MODEL")

print("Testing LLM Configuration:")
print(f"API_KEY: {api_key[:10] if api_key else 'None'}... (length: {len(api_key) if api_key else 0})")
print(f"BASE_URL: {base_url}")
print(f"MODEL: {model}")

try:
    headers = {
        "HTTP-Referer": "https://github.com/atlas-agent/atlas",
        "X-Title": "Atlas Browser Agent"
    }
    client = OpenAI(api_key=api_key, base_url=base_url, default_headers=headers)
    print("\nSending test prompt to OpenRouter...")
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "Hello! Please reply with a single word: 'Success'."}],
        temperature=0.0
    )
    print("\nRESPONSE RECEIVED:")
    print(response.choices[0].message.content)
    print("\nAPI is working perfectly!")
except Exception as e:
    print(f"\nERROR: API call failed!")
    print(str(e))
