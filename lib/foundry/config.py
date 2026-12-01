"""Layered config: defaults < profile < repos/<name>.toml < <repo>/.factory.toml.

The in-repo file is optional so nothing has to be committed into a work repo.
"""
import subprocess
import tomllib
from pathlib import Path

from .paths import FOUNDRY_ROOT

DEFAULT_PROFILE = "personal"
ROLE_EFFORTS = ("low", "medium", "high", "xhigh")


class ConfigError(Exception):
    pass


def deep_merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _read_toml(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path}: {error}") from error


def repo_name(repo_path: Path) -> str:
    """The remote's repo name when there is one: a local clone folder may be renamed."""
    try:
        url = subprocess.run(
            ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return repo_path.resolve().name
    return url.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1].rsplit(":", 1)[-1]


def load_defaults(root: Path = FOUNDRY_ROOT) -> dict:
    """The base layer only: for factory-wide settings, such as insights prices, that don't depend on a repo."""
    return _read_toml(root / "defaults.toml")


def load_config(repo_path: Path, root: Path = FOUNDRY_ROOT) -> dict:
    repo_path = Path(repo_path)
    name = repo_name(repo_path)
    repo_layer = _read_toml(root / "repos" / f"{name}.toml")
    in_repo_layer = _read_toml(repo_path / ".factory.toml")

    profile = in_repo_layer.get("profile") or repo_layer.get("profile") or DEFAULT_PROFILE
    profile_path = root / "profiles" / f"{profile}.toml"
    if not profile_path.is_file():
        raise ConfigError(f"unknown profile '{profile}' (no {profile_path})")

    config = load_defaults(root)
    for layer in (_read_toml(profile_path), repo_layer, in_repo_layer):
        config = deep_merge(config, layer)

    config["profile"] = profile
    config["repo"] = {"name": name, "path": str(repo_path.resolve())}
    resolve_prompts(config, root)
    validate_roles(config)
    return enforce_invariants(config)


def resolve_prompts(config: dict, root: Path = FOUNDRY_ROOT) -> None:
    """Join each role's `prompts` files (paths under <root>/prompts) ahead of its `extra_prompt`.

    Skills only read `extra_prompt`, so they don't need to know prompts are files. Paths that resolve outside
    prompts/ are refused, so an in-repo .factory.toml can't make the factory read arbitrary files.
    """
    base = (root / "prompts").resolve()
    for role_name, role in (config.get("roles") or {}).items():
        if not isinstance(role, dict) or not role.get("prompts"):
            continue
        parts = []
        for rel in role["prompts"]:
            path = (base / rel).resolve()
            if not path.is_relative_to(base):
                raise ConfigError(f"roles.{role_name}.prompts: {rel} is outside {base}")
            if not path.is_file():
                raise ConfigError(f"roles.{role_name}.prompts: no {path}")
            parts.append(path.read_text(encoding="utf-8").strip())
        if (role.get("extra_prompt") or "").strip():
            parts.append(role["extra_prompt"].strip())
        role["extra_prompt"] = "\n\n".join(parts)


def validate_roles(config: dict) -> None:
    """Roles never run at `max` effort, so any effort outside ROLE_EFFORTS is a config error."""
    for name, role in (config.get("roles") or {}).items():
        if not isinstance(role, dict) or "effort" not in role:
            continue
        effort = role["effort"]
        if effort not in ROLE_EFFORTS:
            raise ConfigError(f"roles.{name}.effort: '{effort}' is not one of low, medium, high, xhigh")


def enforce_invariants(config: dict) -> dict:
    """Rules no layer may override: a repo file must not be able to switch merging on at work."""
    approval = config.setdefault("approval", {})
    if approval.get("mode") == "pr-review":
        approval["auto_merge"] = False
    _check_followups(config)
    return config


def _check_followups(config: dict) -> None:
    """Follow-up labels must never equal source.label, or filed items would be picked up as new work."""
    followups = config.get("followups") or {}
    source_label = (config.get("source") or {}).get("label")
    for key in ("findings_label", "feedback_label"):
        label = followups.get(key)
        if source_label and isinstance(label, str) and label.casefold() == str(source_label).casefold():
            raise ConfigError(f"followups.{key} must differ from source.label ('{source_label}')")
    cap = followups.get("max_per_run", 0)
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
        raise ConfigError("followups.max_per_run must be a non-negative integer")


def get_path(config: dict, dotted: str):
    node = config
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node
