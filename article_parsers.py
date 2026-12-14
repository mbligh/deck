"""Parser selection and the offline Mozilla Readability subprocess."""
import json
from pathlib import Path
import subprocess

PARSERS = {"readability", "trafilatura"}
DEFAULT_PARSER = "readability"
CONFIG_PATH = Path(__file__).parent / "metadata" / "sites.json"
READABILITY_SCRIPT = Path(__file__).parent / "readability_extract.js"


def parser_for(url=None, config_path=None):
    """Select a parser by exact hostname; no implicit suffix matching."""
    from urllib.parse import urlsplit
    config = json.loads(Path(config_path or CONFIG_PATH).read_text())
    default = config.get("default_parser", DEFAULT_PARSER)
    overrides = config.get("parser_overrides", {})
    if default not in PARSERS or not isinstance(overrides, dict):
        raise ValueError("Invalid article parser configuration")
    normalized = {}
    for host, parser in overrides.items():
        key = host.lower().rstrip(".")
        if not key or key in normalized or parser not in PARSERS:
            raise ValueError("Invalid or duplicate site parser override")
        normalized[key] = parser
    host = (urlsplit(url).hostname or "").lower().rstrip(".") if url else ""
    return normalized.get(host, default)


class ReadabilityError(RuntimeError):
    """Readability could not be executed or returned an invalid result."""


def extract_readability(html, base_url=None):
    try:
        result = subprocess.run(
            ["node", str(READABILITY_SCRIPT)],
            input=json.dumps({"html": html, "url": base_url}),
            capture_output=True, text=True, timeout=30, check=True,
        )
        cooked = json.loads(result.stdout)
        if cooked is not None and not isinstance(cooked, str):
            raise ValueError("Expected HTML string or null")
        return cooked
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        # Do not expose arbitrary page content in diagnostic output.
        raise ReadabilityError(f"{type(exc).__name__}: Mozilla Readability failed; check nodejs and node-jsdom") from exc
