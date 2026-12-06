"""A profile directory's policy and profile, as the tests read the example and
default ones (the package parses a revision's texts: `policy.parse_policy`,
`profile.parse_profile`)."""

from pathlib import Path

from archbot.policy import Policy, parse_policy
from archbot.profile import Profile, parse_profile


def load_policy(profile_dir: str | Path) -> Policy:
    """parse_policy over a profile directory's `policy.toml` (missing = the defaults)."""
    path = Path(profile_dir) / "policy.toml"
    return parse_policy(path.read_text() if path.is_file() else "")


def load_profile(path: str | Path) -> Profile:
    """parse_profile over a profile directory's files."""
    root = Path(path)
    if not (root / "profile.toml").is_file():
        raise FileNotFoundError(f"profile.toml not found in {root}")
    return parse_profile({name: (root / name).read_text() for name in
                          ("profile.toml", "analysis-format.toml") if (root / name).is_file()})
