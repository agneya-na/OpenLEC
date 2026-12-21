# Quickstart

```bash
git clone https://github.com/agneya-na/OpenLEC.git && cd OpenLEC
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev,yosys]"    # leave out ",yosys" if Yosys is already installed
python examples/run_demo.py
pytest -q
```
