"""SE-AI-VSM Interactive Application Dashboard Entry Point.

Run via:
    streamlit run app.py
or:
    python -m streamlit run app.py
"""

from src.dashboard import render_dashboard

if __name__ == "__main__":
    render_dashboard()
