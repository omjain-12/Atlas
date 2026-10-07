import os, requests, json, time
from dotenv import load_dotenv

load_dotenv()
api_key = os.environ.get('GEMINI_API_KEY')
model = os.environ.get('LLM_MODEL', 'gemini-1.5-flash')
url = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}'
payload = {
    'contents': [{'parts': [{'text': 'Hello, respond with a JSON { "greeting": "hi" }'}]}],
    'generationConfig': {'temperature': 0.0, 'responseMimeType': 'application/json'}
}
start = time.time()
res = requests.post(url, json=payload)
end = time.time()

print("Status:", res.status_code)
if res.status_code == 200:
    print("Response:", res.json()['candidates'][0]['content']['parts'][0]['text'])
print(f"Time: {end-start:.2f}s")
