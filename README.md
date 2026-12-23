err-backend-tox
===============

*This is a [Tox](https://tox.chat/) backend plugin for [Errbot](https://errbot.io/).*


Prerequisites
-------------

Running the Tox backend at runtime requires the native C library `libtoxcore`
(including development headers) and the Python bindings `PyTox` (`pytox`).
Because `pytox` compiles against native `libtoxcore` headers and does not ship
pre-built wheels for modern Python releases, it is declared as an optional
extra (`tox`) rather than a hard package dependency.

Install `libtoxcore` using your operating system package manager or build it
from source before installing `pytox`.


Installation
------------

### Using `pip` (entry point package)

```bash
pip install "git+https://github.com/errbotio/err-backend-tox.git"
# Install PyTox once libtoxcore headers are available:
pip install pytox
```

Errbot will automatically discover the backend via the `errbot.backend_plugins`
entry point. Configure `BACKEND = "Tox"` in your `config.py`.

### Using `BOT_EXTRA_BACKEND_DIR`

```bash
git clone https://github.com/errbotio/err-backend-tox.git
pip install -r err-backend-tox/requirements.txt
```

Then add the following to your `config.py`:

```python
BACKEND = "Tox"
BOT_EXTRA_BACKEND_DIR = "/path/to/err-backend-tox/src"
```


Configuration & Usage
---------------------

Add the following settings to your Errbot `config.py`:

```python
BACKEND = "Tox"

BOT_IDENTITY = {
    "username": "errbot",
}

# Bootstrap node [host, port, public_key] used to join the Tox DHT
TOX_BOOTSTRAP_SERVER = [
    "54.199.139.199",
    33445,
    "7F9C31FE850E97CEFD4C4591DF93FC757C7C12549DDD55F8EEAECC34FE76C029",
]

# Optional: override the state file path (defaults to <BOT_DATA_DIR>/tox.state)
# TOX_STATEFILE = "/path/to/tox.state"

# Bot admins are specified by full Tox addresses / public key hashes
BOT_ADMINS = [
    "F9886B47503FB80E6347CC0907D8000144305796DE54693253AA5E574E5E8106C7D002557189",
]
```

Once started, Errbot logs its Tox ID (`TOX: ID ...`) so you can add it as a
friend in your Tox client, send commands directly, invite it to groupchats (as
a configured bot admin), and exchange file streams.


Testing & Development
---------------------

Requires Python 3.12 or newer. Unit tests mock `pytox` so the test suite can run
without native `libtoxcore` installed.

1. Create a virtual environment and install the plugin with development dependencies:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install ".[dev]"
   ```

2. Run the test suite:

   ```bash
   pytest -v
   ```

3. Run linting, import sorting, and formatting checks (or install the git pre-commit hook):

   ```bash
   ruff check .
   ruff format --check .
   ```

   To run checks automatically before every commit:

   ```bash
   pre-commit install
   pre-commit run --all-files
   ```
