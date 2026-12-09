from flask import Flask, send_from_directory
from pathlib import Path

app = Flask(__name__, static_folder='.', static_url_path='')

@app.get('/')
def home():
    return send_from_directory(Path(__file__).parent, 'index.html')

@app.get('/health')
def health():
    return {'status': 'ok'}
