"""Tests for cli_introspect/path_tokens.py -- the token vocabulary that keeps
cli_introspect/command_manifest.json machine-independent.

The builder (scripts/build_command_manifest.py) tokenises absolute path
defaults; the Pilots API reader (pilots/commands.py) expands them back for the
serving machine. These tests pin both directions and their edge cases.
"""
from __future__ import annotations

from pathlib import Path

from cli_introspect.path_tokens import (
    ALL_TOKENS,
    TOKEN_HOME,
    TOKEN_LOCAL_DATA_ROOT,
    TOKEN_OUTPUT_DIR,
    TOKEN_REPO_ROOT,
    expand_manifest,
    expand_value,
    tokenize_manifest,
    tokenize_value,
)

HOME = Path("/home/alice")
REPO = Path("/home/alice/code/Stockpy")
LDR = Path("/home/alice/.stockpy_local")
OUT = Path("/home/alice/.stockpy_local/output")

# Deliberately listed shortest-first: the tokenizer must pick the LONGEST
# matching root regardless of input order.
ROOTS = [(HOME, TOKEN_HOME), (LDR, TOKEN_LOCAL_DATA_ROOT), (REPO, TOKEN_REPO_ROOT), (OUT, TOKEN_OUTPUT_DIR)]


# --------------------------------------------------------------------------- #
# tokenize_value
# --------------------------------------------------------------------------- #
def test_repo_anchored_default_becomes_repo_token():
    assert tokenize_value("/home/alice/code/Stockpy/output", ROOTS) == "<REPO_ROOT>/output"


def test_root_itself_becomes_bare_token():
    assert tokenize_value("/home/alice/code/Stockpy", ROOTS) == "<REPO_ROOT>"
    assert tokenize_value("/home/alice/.stockpy_local/output", ROOTS) == "<OUTPUT_DIR>"


def test_longest_root_wins_for_nested_roots():
    # OUTPUT_DIR sits inside LOCAL_DATA_ROOT, which sits inside $HOME.
    assert tokenize_value("/home/alice/.stockpy_local/output/briefings", ROOTS) == "<OUTPUT_DIR>/briefings"
    assert tokenize_value("/home/alice/.stockpy_local/models", ROOTS) == "<LOCAL_DATA_ROOT>/models"
    assert tokenize_value("/home/alice/Downloads/x.csv", ROOTS) == "~/Downloads/x.csv"


def test_match_is_on_whole_path_components():
    # A sibling directory sharing the repo's name as a string prefix is NOT the repo.
    assert tokenize_value("/home/alice/code/Stockpy-live/output", ROOTS) == "~/code/Stockpy-live/output"


def test_non_paths_and_relative_paths_pass_through():
    for value in (None, 5, 0.5, True, "", "reports", "./output", "output/x.json", "<REPO_ROOT>/output"):
        assert tokenize_value(value, ROOTS) == value


def test_absolute_path_under_no_root_passes_through():
    # e.g. a deliberate system path default -- not machine-home-specific.
    assert tokenize_value("/tmp/briefings", ROOTS) == "/tmp/briefings"


def test_windows_paths_are_tokenised_with_forward_slashes():
    roots = [(Path("C:\\Users\\bob\\Stockpy"), TOKEN_REPO_ROOT)]
    # str(Path(...)) on POSIX keeps the backslashes literally, which is exactly
    # the string a Windows build would have captured.
    assert tokenize_value("C:\\Users\\bob\\Stockpy\\output\\x", roots) == "<REPO_ROOT>/output/x"


# --------------------------------------------------------------------------- #
# expand_value
# --------------------------------------------------------------------------- #
def test_expand_round_trips_tokenize():
    server = {TOKEN_REPO_ROOT: REPO, TOKEN_OUTPUT_DIR: OUT, TOKEN_LOCAL_DATA_ROOT: LDR, TOKEN_HOME: HOME}
    for original in (
        "/home/alice/code/Stockpy/output",
        "/home/alice/.stockpy_local/output",
        "/home/alice/.stockpy_local/models/m.pkl",
        "/home/alice/Downloads/x.csv",
    ):
        assert expand_value(tokenize_value(original, ROOTS), server) == original


def test_expand_uses_the_serving_machines_roots():
    server = {TOKEN_REPO_ROOT: Path("/srv/stockpy"), TOKEN_OUTPUT_DIR: None, TOKEN_LOCAL_DATA_ROOT: None, TOKEN_HOME: None}
    assert expand_value("<REPO_ROOT>/output", server) == str(Path("/srv/stockpy/output"))


def test_unknown_root_expands_to_none_never_a_literal_token():
    # CONSTRAINT #4: "no known default" (None) instead of handing the webapp
    # form a literal "<OUTPUT_DIR>/x" it would pass to the script.
    server = {TOKEN_REPO_ROOT: REPO, TOKEN_OUTPUT_DIR: None, TOKEN_LOCAL_DATA_ROOT: None, TOKEN_HOME: None}
    assert expand_value("<OUTPUT_DIR>/briefings", server) is None
    assert expand_value("~", server) is None


def test_expand_leaves_untokenised_values_alone():
    server = {t: None for t in ALL_TOKENS}
    for value in (None, 3, False, "reports", "/tmp/x", "~user/x", "<NOT_A_TOKEN>/x", "<REPO_ROOT>x"):
        assert expand_value(value, server) == value


# --------------------------------------------------------------------------- #
# Whole-manifest helpers
# --------------------------------------------------------------------------- #
def _manifest():
    return [
        {
            "name": "tool",
            "options": [
                {"name": "--out", "default": "/home/alice/code/Stockpy/output", "choices": None},
                {"name": "--n", "default": 3, "choices": None},
            ],
            "positionals": [{"name": "path", "default": "/home/alice/.stockpy_local/output/x"}],
            "subcommands": [
                {"name": "sub", "options": [{"name": "--cache", "default": "/home/alice/.cache"}], "positionals": [], "subcommands": []}
            ],
        }
    ]


def test_tokenize_manifest_walks_options_positionals_and_subcommands_without_mutating_input():
    original = _manifest()
    out = tokenize_manifest(original, ROOTS)
    assert out[0]["options"][0]["default"] == "<REPO_ROOT>/output"
    assert out[0]["options"][1]["default"] == 3
    assert out[0]["positionals"][0]["default"] == "<OUTPUT_DIR>/x"
    assert out[0]["subcommands"][0]["options"][0]["default"] == "~/.cache"
    assert original == _manifest(), "tokenize_manifest must return a copy, not mutate its input"


def test_expand_manifest_inverts_tokenize_manifest():
    server = {TOKEN_REPO_ROOT: REPO, TOKEN_OUTPUT_DIR: OUT, TOKEN_LOCAL_DATA_ROOT: LDR, TOKEN_HOME: HOME}
    assert expand_manifest(tokenize_manifest(_manifest(), ROOTS), server) == _manifest()
