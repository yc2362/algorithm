from flask import Flask, jsonify
from study import study

app = Flask(__name__)
app.add_url_rule('/api/study', view_func=study, methods=['POST'])


@app.get('/health')
def health():
    return jsonify(ok=True, service='StudySpace')
