from flask import Flask, send_from_directory
from pathlib import Path

app = Flask(__name__, static_folder='.', static_url_path='')

@app.after_request
def prevent_webapp_cache(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.get('/')
def home():
    return send_from_directory(Path(__file__).parent, 'index.html')

@app.get('/health')
def health():
    return {'status': 'ok'}
