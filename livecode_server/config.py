"""Configuration for livecode.

The config file can be specified using envionment variable
FALCON_CONFIG_FILE.

A sample config file config_sample.yml is provided in the repo.
"""
import os
import yaml

DEFAULT_CONFIG = {
    "runtimes": {
        "python": {
            "image": "fossunited/falcon-python:3.9",
            "command": [],
            "code_filename": "main.py"
        },
        "javascript": {
            "image": "frappedevs/falcon-javascript:latest",
            "command": [],
            "code_filename": "main.js",
            # Node alone takes much of the default 100 MB.
            "memory": 256
        },
        "rust": {
            "image": "fossunited/falcon-rust",
            "command": [],
            "code_filename": "main.rs",
            # The compiler does not fit in the default 100 MB: a run then takes minutes.
            "memory": 256
        },
        "golang": {
            "image": "fossunited/falcon-golang",
            "command": [],
            "code_filename": "main.go"
        },
        "joy": {
            "image": "falcon-joy",
            "command": ["python", "/opt/start.py"],
            "code_filename": "main.py"
        },
        "python-canvas": {
            "image": "livecode-python-canvas",
            "command": ["python", "/opt/startup.py"],
            "code_filename": "main.py"
        }
    }
}

def read_config():
    config_file = os.getenv("FALCON_CONFIG_FILE")
    if config_file:
        config = yaml.safe_load(open(config_file))
        if "api_key" in config and not (isinstance(config["api_key"], str) and len(config["api_key"]) >= 32):
            raise ValueError("api_key must be a text of 32 characters or more. Create one with: "
                             "openssl rand -hex 32. Or remove the line to run without a key.")
        if "max_runs" in config and not (isinstance(config["max_runs"], int) and config["max_runs"] > 0):
            raise ValueError("max_runs must be a number above 0. Set one, or remove the line to use the default.")
        return config
    else:
        return {}

CONFIG = read_config()

def _get_runtime(config, name):
    return config.get('runtimes', {}).get(name)

def get_runtime(name):
    return _get_runtime(CONFIG, name) or _get_runtime(DEFAULT_CONFIG, name)

def has_runtime(name):
    return get_runtime(name) is not None

def get_max_runs():
    """How many programs may run at the same time. Each gets half a CPU."""
    return CONFIG.get("max_runs", 4 * (os.cpu_count() or 1))

def get_container_runtime():
    """The OCI runtime of the containers, such as runsc, or "" for the default of docker."""
    return CONFIG.get("container_runtime") or ""

def get_api_key():
    """Secret that callers must send, or sign a token with, or None to not ask for one."""
    return CONFIG.get("api_key")

def get_allowed_origins():
    """Web pages that may run code, next to the ones Falcon trusts by itself."""
    return [origin.rstrip("/") for origin in CONFIG.get("allowed_origins") or []]
